"""Digital twin with hybrid RL + SDPO: demo-export, pseudonymize, calibrate, train, demo and
the preregistered multi-site campaign."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .calibrate import calibrate, to_records
from .contract import ContractError, load_export, parse_instant, require_pseudonymized, write_export
from .demo_export import PROFILES, generate
from .pipeline import (
    PREREGISTERED_VARIANTS,
    CampaignConfig,
    PipelineConfig,
    demo_chain,
    repool_campaign,
    run,
)
from .pipeline import run_campaign as campaign_run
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


def _floats(text: str) -> tuple[float, ...]:
    return tuple(float(v) for v in text.split(",") if v.strip())


def _sdpo_config(args: argparse.Namespace) -> SDPOConfig:
    return SDPOConfig(
        iterations=args.iterations,
        episodes_per_iteration=args.episodes,
        feedback_every_h=args.feedback_every,
        horizon_h=args.horizon,
        group_size=args.group_size,
        rl_weight=args.rl_weight,
        divergence=args.divergence,
        seed=getattr(args, "seed", 0),
    )


def _pipeline_config(args: argparse.Namespace) -> PipelineConfig:
    return PipelineConfig(
        test_weeks=args.test_weeks,
        tail_h=args.tail,
        parametric_share=args.parametric_share,
        variants=tuple(v for v in args.variants.split(",") if v),
        oracle_episodes=args.oracle_episodes,
        outlier_weight_grid=_floats(args.outlier_weights),
        seed=getattr(args, "seed", 0),
    )


def _train(args: argparse.Namespace) -> None:
    run(args.input, args.output, _sdpo_config(args), _pipeline_config(args))
    print(str(args.output / "report.md"))


def _demo(args: argparse.Namespace) -> None:
    """Whole chain on the synthetic stand-in, with a throwaway key."""
    work: Path = args.workdir
    demo_chain(
        work,
        _sdpo_config(args),
        _pipeline_config(args),
        weeks=args.weeks,
        seed=args.seed,
        profile=args.profile,
    )
    print(str(work / "resultats" / "report.md"))


def _campaign(args: argparse.Namespace) -> None:
    """Preregistered campaign: (profile, seed) clusters in parallel, then pooled."""
    profiles = tuple(v.strip() for v in args.profiles.split(",") if v.strip())
    seeds = tuple(int(v) for v in args.seeds.split(",") if v.strip())
    config = CampaignConfig(profiles=profiles, seeds=seeds, weeks=args.weeks, jobs=args.jobs)
    campaign_run(args.workdir, config, _sdpo_config(args), _pipeline_config(args))
    print(str(args.workdir / "campaign.md"))


def _repool(args: argparse.Namespace) -> None:
    """Re-pool a finished campaign from its cluster reports with the current code."""
    repool_campaign(args.workdir)
    print(str(args.workdir / "campaign.md"))


def _training_arguments(
    parser: argparse.ArgumentParser,
    test_weeks: int = 4,
    outlier_weights: str = "",
    seed: bool = True,
) -> None:
    """Training and evaluation options; defaults follow the preregistration (12 iterations x
    4 episodes, groups of 6, 72 h counterfactual horizon, feedback every 6 h)."""
    parser.add_argument("--iterations", type=int, default=12)
    parser.add_argument("--episodes", type=int, default=4)
    parser.add_argument("--feedback-every", type=int, default=6)
    parser.add_argument("--horizon", type=int, default=72)
    parser.add_argument("--test-weeks", type=int, default=test_weeks)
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
        default=",".join(PREREGISTERED_VARIANTS),
        help="comma-separated variants trained next to the hybrid (empty for none; "
        "indice_complet is an opt-in v1 ablation)",
    )
    parser.add_argument(
        "--outlier-weights",
        default=outlier_weights,
        help="comma-separated hosting weights of the S4 sensitivity (empty to skip)",
    )
    if seed:
        parser.add_argument("--seed", type=int, default=0)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m hospitalos.twin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("demo-export", help="synthetic stand-in of a raw stay export")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--weeks", type=int, default=16)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--profile", choices=sorted(PROFILES), default="A", help="site profile")
    p.set_defaults(func=lambda a: print(json.dumps(generate(a.output, a.weeks, a.seed, a.profile))))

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
    p.add_argument("--profile", choices=sorted(PROFILES), default="A", help="site profile")
    _training_arguments(p)
    p.set_defaults(func=_demo)

    p = sub.add_parser("campaign", help="preregistered multi-site campaign (bench v2)")
    p.add_argument("--workdir", type=Path, required=True)
    p.add_argument("--profiles", default="A,B,C", help="comma-separated site profiles")
    p.add_argument("--seeds", default="0,1,2", help="comma-separated seeds")
    p.add_argument("--weeks", type=int, default=30, help="weeks per synthetic export")
    p.add_argument("--jobs", type=int, default=4, help="clusters run in parallel")
    _training_arguments(p, test_weeks=11, outlier_weights="2,6,12", seed=False)
    p.set_defaults(func=_campaign)

    p = sub.add_parser(
        "repool", help="recompute the pooled report of a finished campaign (no retraining)"
    )
    p.add_argument("--workdir", type=Path, required=True)
    p.set_defaults(func=_repool)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (ContractError, ValueError, OSError) as exc:
        print(f"twin: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
