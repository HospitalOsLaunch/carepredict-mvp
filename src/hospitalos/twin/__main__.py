"""Digital twin with hybrid RL + SDPO: demo-export, pseudonymize, calibrate, train, demo."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path

from .calibrate import calibrate, to_records
from .contract import ContractError, load_export, parse_instant, require_pseudonymized, write_export
from .demo_export import generate
from .pipeline import PipelineConfig, run
from .pseudonymize import PseudonymizationPolicy, Pseudonymizer, load_key
from .sdpo import SDPOConfig


def _pseudonymize(args: argparse.Namespace) -> None:
    if args.output.exists() and any(args.output.iterdir()):
        raise FileExistsError(args.output)
    end = parse_instant(args.extraction_end) if args.extraction_end else None
    export = load_export(args.stays, args.capacity, extraction_end=end)
    policy = PseudonymizationPolicy(k_min=args.k_min, max_shift_weeks=args.max_shift_weeks)
    result, report = Pseudonymizer(load_key(args.key_file), args.site_label, policy).apply(export)
    write_export(result, args.output)
    (args.output / "pseudonymisation.json").write_text(json.dumps(report, indent=1) + "\n")
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "rows_valid_in",
                    "rows_out",
                    "rows_censored_in_progress",
                    "units_removed_below_k",
                )
            }
        )
    )


def _calibrate(args: argparse.Namespace) -> None:
    export = load_export(args.input / "sejours.csv", args.input / "capacite.csv")
    require_pseudonymized(export)
    calibrate(to_records(export), k_min=args.k_min).save(args.output)
    print(str(args.output))


def _sdpo_config(args: argparse.Namespace) -> SDPOConfig:
    return SDPOConfig(
        iterations=args.iterations,
        episodes_per_iteration=args.episodes,
        feedback_every_h=args.feedback_every,
        horizon_h=args.horizon,
        group_size=args.group_size,
        rl_weight=args.rl_weight,
        divergence=args.divergence,
        seed=args.seed,
    )


def _pipeline_config(args: argparse.Namespace) -> PipelineConfig:
    return PipelineConfig(
        test_weeks=args.test_weeks,
        tail_h=args.tail,
        parametric_share=args.parametric_share,
        variants=tuple(v for v in args.variants.split(",") if v),
        oracle_episodes=args.oracle_episodes,
        seed=args.seed,
    )


def _train(args: argparse.Namespace) -> None:
    run(args.input, args.output, _sdpo_config(args), _pipeline_config(args))
    print(str(args.output / "report.md"))


def _demo(args: argparse.Namespace) -> None:
    """Whole chain on the synthetic stand-in, with a throwaway key."""
    work: Path = args.workdir
    if work.exists() and any(work.iterdir()):
        raise FileExistsError(work)
    raw, pseudo = work / "brut_enclave", work / "pseudonymise"
    print(json.dumps(generate(raw, weeks=args.weeks, seed=args.seed)))
    key = work / "enclave_cle.bin"
    key.write_bytes(secrets.token_hex(32).encode())
    key.chmod(0o600)
    export = load_export(raw / "sejours.csv", raw / "capacite.csv")
    result, report = Pseudonymizer(load_key(key), "site-demo", PseudonymizationPolicy()).apply(
        export
    )
    write_export(result, pseudo)
    (pseudo / "pseudonymisation.json").write_text(json.dumps(report, indent=1) + "\n")
    run(pseudo, work / "resultats", _sdpo_config(args), _pipeline_config(args))
    print(str(work / "resultats" / "report.md"))


def _training_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--iterations", type=int, default=12)
    parser.add_argument("--episodes", type=int, default=4)
    parser.add_argument("--feedback-every", type=int, default=3)
    parser.add_argument("--horizon", type=int, default=24)
    parser.add_argument("--test-weeks", type=int, default=4)
    parser.add_argument(
        "--tail", type=int, default=72, help="hours of usual practice after each test window"
    )
    parser.add_argument("--parametric-share", type=float, default=0.3)
    parser.add_argument("--oracle-episodes", type=int, default=2)
    parser.add_argument("--group-size", type=int, default=6)
    parser.add_argument("--rl-weight", type=float, default=0.5, help="0 = pure SDPO, 1 = GRPO")
    parser.add_argument("--divergence", choices=("reverse_kl", "jsd"), default="reverse_kl")
    parser.add_argument(
        "--variants",
        default="grpo,sdpo_pur,sc_sdpo,indice_complet",
        help="comma-separated ablations trained next to the hybrid (empty for none)",
    )
    parser.add_argument("--seed", type=int, default=0)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m hospitalos.twin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("demo-export", help="synthetic stand-in of a raw stay export")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--weeks", type=int, default=16)
    p.add_argument("--seed", type=int, default=7)
    p.set_defaults(func=lambda a: print(json.dumps(generate(a.output, a.weeks, a.seed))))

    p = sub.add_parser("pseudonymize", help="keyed pseudonymization (inside the enclave)")
    p.add_argument("--stays", type=Path, required=True)
    p.add_argument("--capacity", type=Path, required=True)
    p.add_argument("--key-file", type=Path)
    p.add_argument("--site-label", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--extraction-end",
        help="ISO instant of the extraction (default: extraction.json next to the stays)",
    )
    p.add_argument("--k-min", type=int, default=5)
    p.add_argument("--max-shift-weeks", type=int, default=26)
    p.set_defaults(func=_pseudonymize)

    p = sub.add_parser("calibrate", help="aggregate-only calibration of the twin")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--k-min", type=int, default=5)
    p.set_defaults(func=_calibrate)

    p = sub.add_parser("train", help="SDPO training and paired held-out evaluation")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    _training_arguments(p)
    p.set_defaults(func=_train)

    p = sub.add_parser("demo", help="whole chain on the synthetic stand-in")
    p.add_argument("--workdir", type=Path, required=True)
    p.add_argument("--weeks", type=int, default=16)
    _training_arguments(p)
    p.set_defaults(func=_demo)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (ContractError, ValueError, OSError) as exc:
        print(f"twin: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
