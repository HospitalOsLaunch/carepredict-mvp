"""Command line: `python -m causaltwin <command>`.

    init      draft a spec from a data file (review the graph before building)
    build     pseudonymize, build the panel, fit the twin, write the build report
    validate  temporal holdout, refutations, experiments versus observation
    export    post-training files (causal QA, SDPO hints, preferences, trajectories)
    run       build + validate + export
    demo      synthetic enterprise data with a known truth, then the full chain

The pseudonymization key comes from the environment variable CAUSALTWIN_KEY (at least 32
bytes). `--demo-key` uses a public key, for synthetic data only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .demo import DOMAINS
from .export import ExportConfig
from .pipeline import Prepared, build, prepare, run_export, run_validation
from .privacy import DEMO_KEY, load_key
from .scm import CausalTwin
from .spec import infer_spec, load_spec
from .table import read_table


def _key(args: argparse.Namespace) -> tuple[bytes, bool]:
    if args.demo_key:
        print("warning: public demo key, never use it on real data", file=sys.stderr)
        return DEMO_KEY, True
    return load_key(), False


def _prepare(args: argparse.Namespace) -> Prepared:
    key, demo = _key(args)
    return prepare(load_spec(args.spec), key, demo)


def _export_config(args: argparse.Namespace) -> ExportConfig:
    return ExportConfig(
        qa_per_pair=args.qa,
        hint_states=args.hints,
        preference_states=args.preferences,
        trajectories=args.trajectories,
        horizon=args.horizon,
        effect_variants=args.variants,
        include_unidentified=args.include_unidentified,
        row_level=args.row_level,
        lang=args.lang,
        seed=args.seed,
    )


def _init(args: argparse.Namespace) -> None:
    table = read_table(args.data)
    spec, notes = infer_spec(
        table,
        data=str(Path(args.data).resolve()),
        name=args.name,
        time=args.time,
        entity=args.entity,
        actions=[a for a in args.actions.split(",") if a],
        outcomes=[o for o in args.outcomes.split(",") if o],
    )
    spec.save(args.out)
    print(f"draft spec written to {args.out}")
    for note in notes:
        print(f"- {note}")


def _build(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    _, report = build(prepared, Path(args.workdir))
    print(json.dumps({"identification": report["identification"]}, indent=2, default=str))


def _validate(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    report = run_validation(prepared, Path(args.workdir), args.repeats)
    print(json.dumps({"warnings": report["warnings"]}, indent=2))


def _load_twin(prepared: Prepared, workdir: Path) -> tuple[CausalTwin, dict[str, Any]]:
    report_path = workdir / "build_report.json"
    if not report_path.exists():
        return build(prepared, workdir)
    twin = CausalTwin.from_dict(prepared.spec, json.loads((workdir / "twin.json").read_text()))
    return twin, json.loads(report_path.read_text())


def _export(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    workdir = Path(args.workdir)
    twin, report = _load_twin(prepared, workdir)
    validation_path = workdir / "validation.json"
    validation = json.loads(validation_path.read_text()) if validation_path.exists() else None
    manifest = run_export(prepared, twin, workdir, report, validation, _export_config(args))
    print(json.dumps(manifest["counts"], indent=2))


def _run(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    workdir = Path(args.workdir)
    twin, report = build(prepared, workdir)
    validation = run_validation(prepared, workdir, args.repeats)
    manifest = run_export(prepared, twin, workdir, report, validation, _export_config(args))
    print(json.dumps({"warnings": validation["warnings"], "exports": manifest["counts"]}, indent=2))


def _demo(args: argparse.Namespace) -> None:
    workdir = Path(args.workdir)
    info = DOMAINS[args.domain](workdir / "data", seed=args.seed)
    args.spec, args.demo_key = str(info["spec"]), True
    _run(args)
    truth = info["truth"]
    built = json.loads((workdir / "build_report.json").read_text())
    rows = [
        {
            "edge": i["edge"],
            "identification": i["identification"],
            "twin": round(i["estimate"], 3),
            "observational": round(i["observational_estimate"], 3),
            "truth": truth.get(i["source"]),
        }
        for i in built["identification"]
    ]
    (workdir / "truth_check.json").write_text(json.dumps(rows, indent=2))
    print(json.dumps({"truth_check": rows}, indent=2))


def _export_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--qa", type=int, default=6, help="questions per (action, outcome) and rung")
    p.add_argument("--hints", type=int, default=40)
    p.add_argument("--preferences", type=int, default=40)
    p.add_argument("--trajectories", type=int, default=8)
    p.add_argument("--horizon", type=int, default=7)
    p.add_argument("--variants", type=int, default=8, help="effect variants for preferences")
    p.add_argument("--include-unidentified", action="store_true")
    p.add_argument("--row-level", action="store_true", help="contexts from pseudonymized rows")
    p.add_argument("--lang", choices=("en", "fr"), default="en")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--repeats", type=int, default=5, help="refutation repeats")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="causaltwin", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="draft a spec from a data file")
    p.add_argument("--data", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--name", default="twin")
    p.add_argument("--time")
    p.add_argument("--entity")
    p.add_argument("--actions", default="")
    p.add_argument("--outcomes", default="")
    p.set_defaults(func=_init)

    for name, func in (
        ("build", _build),
        ("validate", _validate),
        ("export", _export),
        ("run", _run),
    ):
        p = sub.add_parser(name)
        p.add_argument("--spec", required=True)
        p.add_argument("--workdir", required=True)
        p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
        _export_args(p)
        p.set_defaults(func=func)

    p = sub.add_parser("demo", help="synthetic enterprise data with a known truth")
    p.add_argument("--workdir", required=True)
    p.add_argument("--domain", choices=sorted(DOMAINS), default="retail")
    _export_args(p)
    p.set_defaults(func=_demo)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
