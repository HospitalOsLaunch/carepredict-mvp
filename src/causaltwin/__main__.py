"""Command line: `python -m causaltwin <command>`.

    init      draft a spec from a data file (review the graph before building)
    build     pseudonymize, build the panel, fit the twin, write the build report
    validate  temporal holdout, refutations, experiments versus observation
    export    post-training files (causal QA, SDPO hints, preferences, trajectories,
              virtual experiments, transitions, tool-calling episodes, lab formats)
    run       build + validate + export
    refresh   rebuild on new data, new version, drift report against the previous one
    serve     HTTP environment server (reset / step / tool calls)
    score     grade model outputs on exported RFT items (or a reference baseline)
    evaluate  ask a model every RFT item, grade it beside the baselines (resumable)
    episodes  a model plays whole episodes (event layer included) beside reference policies
    multi     several agents run the twin together (a model plays some or all of them)
    bench     the preregistered bench v4: the four pillars together, gates, criteria, report
    demo      synthetic enterprise data with a known truth, then the full chain

The pseudonymization key comes from the environment variable CAUSALTWIN_KEY (at least 32
bytes). `--demo-key` uses a public key, accepted only for specs that declare synthetic
data (`privacy.synthetic_data`).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from .audit import prerequisites, require
from .bench import ARMS as BENCH_ARMS
from .bench import CONFIRMATORY_ARMS, FROZEN, PROFILES, Cluster, GateError, run_bench
from .demo import DOMAINS
from .dynamics import EventTwinEnv
from .episodes import REFERENCES, episode_set, load_episodes, model_agent, run_model, run_references
from .episodes import estimate as episode_estimate
from .episodes import render_report as render_episode_report
from .episodes import report as episode_report
from .evaluate import (
    anthropic_backend,
    estimate,
    graded_rows,
    load_items,
    load_predictions,
    render_report,
)
from .evaluate import report as eval_report
from .evaluate import run as eval_run
from .export import ExportConfig, read_jsonl
from .formats import BASELINES, baseline_outputs, score
from .multiagent import REFERENCES as MULTI_REFERENCES
from .multiagent import MultiAgentEnv, reference_policy
from .multiagent import estimate as multi_estimate
from .multiagent import model_agent as multi_model_agent
from .multiagent import render_report as render_multi_report
from .multiagent import report as multi_report
from .multiagent import run_model as multi_run_model
from .multiagent import run_references as multi_run_references
from .pipeline import Prepared, build, make_envs, prepare, run_export, run_validation
from .privacy import DEMO_KEY, load_key
from .scm import CausalTwin
from .server import EnvService, make_server
from .spec import infer_spec, load_spec
from .table import read_table
from .versioning import drift, load_index, load_version, render_drift


def _key(args: argparse.Namespace) -> tuple[bytes, bool]:
    if args.demo_key:
        print("warning: public demo key, never use it on real data", file=sys.stderr)
        return DEMO_KEY, True
    return load_key(), False


def _prepare(args: argparse.Namespace) -> Prepared:
    key, demo = _key(args)
    return prepare(load_spec(args.spec), key, demo, window=getattr(args, "window", None))


def _names(text: str | None) -> tuple[str, ...]:
    return tuple(x for x in (text or "").split(",") if x)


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
        virtual_experiments=args.virtual_experiments,
        experiment_units=args.experiment_units,
        transition_states=args.transitions,
        episodes=args.episodes,
        plan_horizon=args.plan_horizon,
        anchor=args.anchor,
        driver_jitter=args.jitter,
        epistemic=not args.no_epistemic,
        scenarios=_names(args.scenarios) or None,
        ood_scenarios=_names(args.ood_scenarios),
        shards=args.shards,
        jobs=args.jobs,
        lab=not args.no_lab,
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


def _refresh(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    workdir = Path(args.workdir)
    before = load_index(workdir)
    twin, report = build(prepared, workdir)
    after = load_index(workdir)
    if before and after[-1]["hash"] != before[-1]["hash"]:
        old = load_version(workdir, before[-1])
        new = load_version(workdir, after[-1])
        result = drift(old, new, before[-1], after[-1], args.threshold)
    else:
        note = "first version" if not before else "twin unchanged"
        result = {"status": "PROTOTYPE_UNVALIDATED", "note": note, "drift": False, "effects": []}
    (workdir / "drift.json").write_text(json.dumps(result, indent=2, default=str))
    if "threshold_z" in result:
        (workdir / "drift.md").write_text(render_drift(result))
    summary: dict[str, Any] = {
        "version": after[-1]["version"],
        "drift": result["drift"],
        "flagged": result.get("flagged_effects", []),
    }
    if not args.skip_validation:
        validation = run_validation(prepared, workdir, args.repeats)
        summary["warnings"] = validation["warnings"]
        if args.export:
            manifest = run_export(prepared, twin, workdir, report, validation, _export_config(args))
            summary["exports"] = manifest["counts"]
    print(json.dumps(summary, indent=2))
    if args.fail_on_drift and result["drift"]:
        sys.exit(3)


def _serve(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    workdir = Path(args.workdir)
    twin, _ = _load_twin(prepared, workdir)
    config = _export_config(args)
    if config.row_level and not prepared.spec.privacy.allow_row_level_export:
        raise PermissionError("row-level episodes are not allowed by the spec privacy section")
    require(prerequisites(prepared.spec, prepared.privacy, config.row_level, config.anchor))
    service = EnvService(make_envs(twin, prepared.panel, config))
    token = os.environ.get("CAUSALTWIN_SERVER_TOKEN", "")
    server = make_server(
        service,
        args.host,
        args.port,
        token,
        allow_no_token=args.allow_no_token,
        max_connections=args.max_connections,
    )
    print(f"serving {prepared.spec.name} on http://{args.host}:{server.server_address[1]}")
    if not token and args.allow_no_token:
        print("warning: no CAUSALTWIN_SERVER_TOKEN on a non-local address", file=sys.stderr)
    server.serve_forever()


def _image_requirements() -> str:
    """The demo image's hash-locked requirements: numpy from requirements.lock, then
    requirements-agentenv.lock (resolved against it), both at the repository root."""
    root = Path(__file__).resolve().parents[2]
    main, extra = root / "requirements.lock", root / "requirements-agentenv.lock"
    if not (main.exists() and extra.exists()):
        raise SystemExit(
            "--env-demo needs the repository's requirements.lock and its agentenv lock"
        )
    block: list[str] = []
    for line in main.read_text().splitlines():
        if block and not line.startswith(" "):
            break
        if line.startswith("numpy==") or block:
            block.append(line)
    if not block:
        raise SystemExit("requirements.lock pins no numpy")
    return "\n".join(block) + "\n" + extra.read_text()


def _agentenv(args: argparse.Namespace) -> None:
    from .adapters.agentenv import AgentEnvCore, DemoImage, serve, write_task

    prepared = _prepare(args)
    twin, _ = _load_twin(prepared, Path(args.workdir))
    config = _export_config(args)
    if config.row_level and not prepared.spec.privacy.allow_row_level_export:
        raise PermissionError("row-level episodes are not allowed by the spec privacy section")
    # what an agent sees leaves the enclave: the same prerequisites as an export
    require(prerequisites(prepared.spec, prepared.privacy, config.row_level, config.anchor))
    envs = make_envs(twin, prepared.panel, config, args.length)
    core = AgentEnvCore(envs, args.plan_horizon, args.data_dir, args.name)
    if args.write_task:
        image = None
        if args.env_demo:
            serve_args = ["--lang", args.lang, "--length", str(core.env.horizon)]
            serve_args += ["--plan-horizon", str(args.plan_horizon), "--name", core.name]
            if args.scenarios:
                serve_args += ["--scenarios", args.scenarios]
            image = DemoImage(args.env_demo, _image_requirements(), tuple(serve_args))
        episodes = episode_set(list(core.envs), args.n_episodes, args.seed)
        written = write_task(Path(args.write_task), core, episodes, args.pass_score, image)
        print(f"wrote {len(written)} files for {core.name} in {args.write_task}")
        return
    if args.episode_seed is not None:
        core.load(
            [{"kind": "data", "data": {"seed": args.episode_seed, "scenario": args.scenario}}]
        )
    print(f"serving {core.name} (AgentEnv) on http://{args.host}:{args.port}")
    serve(core, args.host, args.port)


def _score(args: argparse.Namespace) -> None:
    items = read_jsonl(Path(args.items))
    if args.baseline:
        outputs = baseline_outputs(items, args.baseline)
    else:
        outputs = {
            str(r["id"]): str(r.get("output_text", "")) for r in read_jsonl(Path(args.predictions))
        }
    report = score(items, outputs)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


def _evaluate(args: argparse.Namespace) -> None:
    items = load_items([Path(p) for p in args.items], _names(args.splits))
    out = Path(args.out)
    settings = {
        "provider": args.provider,
        "effort": args.effort or None,
        "thinking": args.thinking or None,
        "max_tokens": args.max_tokens,
        "fallbacks": args.fallbacks,
        "concurrency": args.concurrency,
        "items_files": [str(p) for p in args.items],
        "splits": list(_names(args.splits)),
    }
    if args.dry_run:
        if args.price_in is None or args.price_out is None:
            raise SystemExit("--dry-run needs --price-in and --price-out (USD per million tokens)")
        print(json.dumps(estimate(items, args.assume_output_tokens, args.price_in, args.price_out)))
        return
    predictions_path = out / "predictions.jsonl"
    if not args.report_only:
        backend = anthropic_backend(
            args.model,
            max_tokens=args.max_tokens,
            effort=args.effort or None,
            thinking=args.thinking or None,
            fallbacks=args.fallbacks,
        )

        def progress(k: int, n: int, record: dict[str, Any]) -> None:
            status = "error " + str(record["error"]) if record["error"] else record["stop_reason"]
            print(f"[{k}/{n}] {record['id']} {status} {record['seconds']}s", file=sys.stderr)

        counts = eval_run(
            items, backend, predictions_path, args.concurrency, args.limit, progress=progress
        )
        print(json.dumps(counts), file=sys.stderr)
    predictions = load_predictions(predictions_path)
    rep = eval_report(
        items, predictions, args.model, settings, args.price_in, args.price_out, args.seed
    )
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(rep, indent=2))
    (out / "report.md").write_text(render_report(rep))
    with (out / "graded.jsonl").open("w") as fh:
        for row in graded_rows(items, predictions):
            fh.write(json.dumps(row) + "\n")
    print(render_report(rep))


def _warn_myopic(twin: CausalTwin, args: argparse.Namespace, settings: dict[str, Any]) -> None:
    """A window shorter than the longest lead time + 1 never sees what an order or a delayed
    change brings, only what it costs: references become myopic."""
    spec = twin.spec
    delays = {x.lever: x.delay for x in spec.dynamics.levers}
    delays.update({x.order: x.lead_time for x in spec.systems if x.type == "inventory"})
    # an approval adds its answer delay before the lever's own lead time
    lead = max(
        [*delays.values(), *(x.delay + delays.get(x.lever, 0) for x in spec.governance.approvals)],
        default=0,
    )
    if min(args.regret_horizon, args.plan_horizon) <= lead:
        warning = (
            f"regret/plan horizon {min(args.regret_horizon, args.plan_horizon)} does not cover "
            f"the longest lead time ({lead}) + 1: references are myopic"
        )
        settings["warnings"] = [warning]
        print(f"warning: {warning}", file=sys.stderr)


def _episodes(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    twin, _ = _load_twin(prepared, Path(args.workdir))
    config = _export_config(args)
    if config.row_level and not prepared.spec.privacy.allow_row_level_export:
        raise PermissionError("row-level episodes are not allowed by the spec privacy section")
    # the prompts leave the enclave: the same prerequisites as an export
    require(prerequisites(prepared.spec, prepared.privacy, config.row_level, config.anchor))
    envs = {e.scenario_name: e for e in make_envs(twin, prepared.panel, config, args.length)}
    episodes = episode_set(list(envs), args.n_episodes, args.seed)
    policies = _names(args.references) or REFERENCES
    for needed in ("keep", "oracle"):
        if needed not in policies:
            policies = (*policies, needed)
    out = Path(args.out)
    settings = {
        "length": next(iter(envs.values())).horizon,
        "regret_horizon": args.regret_horizon,
        "plan_horizon": args.plan_horizon,
        "samples": args.samples,
        "references": list(policies),
        "scenarios": sorted(envs),
        "seed": args.seed,
        "lang": args.lang,
        "provider": args.provider,
        "effort": args.effort or None,
        "thinking": args.thinking or None,
        "max_tokens": args.max_tokens,
        "fallbacks": args.fallbacks,
        "disclose_effects": args.disclose_effects,
    }
    _warn_myopic(twin, args, settings)
    if args.dry_run:
        if args.price_in is None or args.price_out is None:
            raise SystemExit("--dry-run needs --price-in and --price-out (USD per million tokens)")
        rough = episode_estimate(
            episodes, envs, args.assume_output_tokens, args.price_in, args.price_out
        )
        print(json.dumps(rough))
        return
    out.mkdir(parents=True, exist_ok=True)
    twin_hash = hashlib.sha256(
        json.dumps(twin.to_dict(), sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    fingerprint = {
        "twin": twin_hash,
        "episodes": [e.id for e in episodes],
        **{k: settings[k] for k in ("length", "regret_horizon", "plan_horizon", "samples")},
        "references": list(policies),
        "seed": args.seed,
        "lang": args.lang,
    }
    refs_path, meta_path = out / "references.jsonl", out / "references.meta.json"
    if meta_path.exists() and json.loads(meta_path.read_text()) == fingerprint:
        references: dict[str, dict[str, dict[str, Any]]] = {}
        for r in read_jsonl(refs_path):
            references.setdefault(str(r["policy"]), {})[str(r["id"])] = r
    else:
        references = run_references(
            episodes, envs, policies, args.plan_horizon, args.samples, args.regret_horizon
        )
        with refs_path.open("w") as fh:
            for name, records in references.items():
                for record in records.values():
                    fh.write(json.dumps({"policy": name, **record}, ensure_ascii=False) + "\n")
        meta_path.write_text(json.dumps(fingerprint, indent=2))
    model = None if args.model == "none" else args.model
    model_records: dict[str, dict[str, Any]] | None = None
    if model is not None:
        path = out / "episodes.jsonl"
        if not args.report_only:
            backend = anthropic_backend(
                model,
                max_tokens=args.max_tokens,
                effort=args.effort or None,
                thinking=args.thinking or None,
                fallbacks=args.fallbacks,
            )

            def progress(k: int, n: int, record: dict[str, Any]) -> None:
                status = record["error"] or f"return {record['return']:.1f}"
                print(f"[{k}/{n}] {record['id']} {status} {record['seconds']}s", file=sys.stderr)

            counts = run_model(
                episodes,
                envs,
                model_agent(backend, disclose_effects=args.disclose_effects),
                path,
                args.concurrency,
                args.limit,
                args.regret_horizon,
                progress=progress,
            )
            print(json.dumps(counts), file=sys.stderr)
        model_records = load_episodes(path)
    rep = episode_report(
        episodes,
        references,
        model_records,
        model,
        settings,
        args.price_in,
        args.price_out,
        args.seed,
        checks=twin.spec.checks,
    )
    (out / "report.json").write_text(json.dumps(rep, indent=2))
    (out / "report.md").write_text(render_episode_report(rep))
    print(render_episode_report(rep))


def _multi(args: argparse.Namespace) -> None:
    prepared = _prepare(args)
    twin, _ = _load_twin(prepared, Path(args.workdir))
    if not twin.spec.multiagent.active:
        raise SystemExit("the spec has no multiagent section")
    config = _export_config(args)
    if config.row_level and not prepared.spec.privacy.allow_row_level_export:
        raise PermissionError("row-level episodes are not allowed by the spec privacy section")
    # the prompts leave the enclave: the same prerequisites as an export
    require(prerequisites(prepared.spec, prepared.privacy, config.row_level, config.anchor))
    envs: dict[str, MultiAgentEnv] = {}
    for e in make_envs(twin, prepared.panel, config, args.length):
        if not isinstance(e, EventTwinEnv):
            raise SystemExit("several agents need the event layer")
        envs[e.scenario_name] = MultiAgentEnv(e)
    first = next(iter(envs.values()))
    agents = list(first.order)
    controlled = list(_names(args.agents)) or agents
    unknown = set(controlled) - set(agents)
    if unknown:
        raise SystemExit(f"unknown agents {sorted(unknown)}; the spec has {agents}")
    if args.others not in MULTI_REFERENCES:
        raise SystemExit(f"--others must be one of {MULTI_REFERENCES}")
    episodes = episode_set(list(envs), args.n_episodes, args.seed)
    policies = _names(args.references) or MULTI_REFERENCES
    for needed in ("keep", "oracle"):
        if needed not in policies:
            policies = (*policies, needed)
    out = Path(args.out)
    model = None if args.model == "none" else args.model
    settings: dict[str, Any] = {
        "length": first.horizon,
        "regret_horizon": args.regret_horizon,
        "plan_horizon": args.plan_horizon,
        "samples": args.samples,
        "references": list(policies),
        "scenarios": sorted(envs),
        "seed": args.seed,
        "lang": args.lang,
        "agents": agents,
        "controlled": controlled if model is not None else [],
        "others": args.others,
        "provider": args.provider,
        "effort": args.effort or None,
        "thinking": args.thinking or None,
        "max_tokens": args.max_tokens,
        "fallbacks": args.fallbacks,
    }
    _warn_myopic(twin, args, settings)
    if args.dry_run:
        if args.price_in is None or args.price_out is None:
            raise SystemExit("--dry-run needs --price-in and --price-out (USD per million tokens)")
        rough = multi_estimate(
            episodes, envs, controlled, args.assume_output_tokens, args.price_in, args.price_out
        )
        print(json.dumps(rough))
        return
    out.mkdir(parents=True, exist_ok=True)
    twin_hash = hashlib.sha256(
        json.dumps(twin.to_dict(), sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    fingerprint = {
        "twin": twin_hash,
        "episodes": [e.id for e in episodes],
        **{k: settings[k] for k in ("length", "regret_horizon", "plan_horizon", "samples")},
        "references": list(policies),
        "seed": args.seed,
        "lang": args.lang,
    }
    refs_path, meta_path = out / "references.jsonl", out / "references.meta.json"
    if meta_path.exists() and json.loads(meta_path.read_text()) == fingerprint:
        references: dict[str, dict[str, dict[str, Any]]] = {}
        for r in read_jsonl(refs_path):
            references.setdefault(str(r["policy"]), {})[str(r["id"])] = r
    else:
        references = multi_run_references(
            episodes, envs, policies, args.plan_horizon, args.samples, args.regret_horizon
        )
        with refs_path.open("w") as fh:
            for name, records in references.items():
                for record in records.values():
                    fh.write(json.dumps({"policy": name, **record}, ensure_ascii=False) + "\n")
        meta_path.write_text(json.dumps(fingerprint, indent=2))
    model_records: dict[str, dict[str, Any]] | None = None
    if model is not None:
        path = out / "episodes.jsonl"
        if not args.report_only:
            backend = anthropic_backend(
                model,
                max_tokens=args.max_tokens,
                effort=args.effort or None,
                thinking=args.thinking or None,
                fallbacks=args.fallbacks,
            )

            def progress(k: int, n: int, record: dict[str, Any]) -> None:
                status = record["error"] or f"team return {record['return']:.1f}"
                print(f"[{k}/{n}] {record['id']} {status} {record['seconds']}s", file=sys.stderr)

            counts = multi_run_model(
                episodes,
                envs,
                multi_model_agent(backend),
                controlled,
                reference_policy(args.others, args.plan_horizon, args.samples),
                path,
                args.concurrency,
                args.limit,
                args.regret_horizon,
                progress=progress,
            )
            print(json.dumps(counts), file=sys.stderr)
        model_records = load_episodes(path)
    rep = multi_report(
        episodes,
        references,
        agents,
        model_records,
        model,
        settings,
        args.price_in,
        args.price_out,
        args.seed,
        checks=twin.spec.checks,
    )
    (out / "report.json").write_text(json.dumps(rep, indent=2))
    (out / "report.md").write_text(render_multi_report(rep))
    print(render_multi_report(rep))


def _cluster(text: str) -> Cluster:
    profile, digits = text[:1], text[1:]
    if profile not in PROFILES or not digits.isdigit():
        raise SystemExit(
            f"cluster {text!r}: a profile ({', '.join(PROFILES)}) then a seed, e.g. A0"
        )
    return Cluster(profile, int(digits))


def _bench(args: argparse.Namespace) -> None:
    plan = FROZEN if args.episodes is None else dataclasses.replace(FROZEN, episodes=args.episodes)
    if args.clusters:
        clusters = [_cluster(x) for x in _names(args.clusters)]
    elif args.dev:
        clusters = plan.dev_clusters()
    else:
        clusters = plan.clusters()
    model = None if args.model == "none" else args.model
    arms = _names(args.arms) or CONFIRMATORY_ARMS
    unknown = set(arms) - set(BENCH_ARMS)
    if unknown:
        raise SystemExit(f"unknown arms {sorted(unknown)}; known: {', '.join(BENCH_ARMS)}")
    backend = None
    if model is not None and not args.report_only and not args.dry_run:
        backend = anthropic_backend(
            model,
            max_tokens=plan.max_tokens,
            effort=plan.effort,
            thinking=plan.thinking,
            fallbacks=plan.fallbacks,
        )
    out = Path(args.out)
    try:
        run_bench(
            plan,
            clusters,
            out,
            model=model,
            backend=backend,
            arms=arms,
            jobs=args.jobs,
            concurrency=args.concurrency,
            limit=args.limit,
            price_in=args.price_in,
            price_out=args.price_out,
            dry_run=args.dry_run,
            report_only=args.report_only,
            output_tokens=args.assume_output_tokens,
        )
    except GateError as exc:
        print(f"{exc} (see {out / 'report.md'})", file=sys.stderr)
        raise SystemExit(4) from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not args.dry_run:
        print((out / "report.md").read_text())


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
    p.add_argument("--virtual-experiments", type=int, default=3, help="tables per pair")
    p.add_argument("--experiment-units", type=int, default=40)
    p.add_argument("--transitions", type=int, default=30, help="states (all actions each)")
    p.add_argument("--episodes", type=int, default=8, help="tool-calling episodes")
    p.add_argument("--plan-horizon", type=int, default=3, help="planner expert horizon")
    p.add_argument("--anchor", type=float, default=0.0, help="history anchor in [0, 1]")
    p.add_argument("--jitter", type=float, default=0.1, help="driver smoothing (share of sd)")
    p.add_argument("--no-epistemic", action="store_true", help="variants: priors only")
    p.add_argument("--scenarios", help="comma-separated scenarios (default: all)")
    p.add_argument("--ood-scenarios", help="scenarios held out as the test_ood split")
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--jobs", type=int, default=1, help="parallel processes over shards")
    p.add_argument("--no-lab", action="store_true", help="skip the lab formats")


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

    p = sub.add_parser("refresh", help="rebuild on new data and report drift")
    p.add_argument("--spec", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
    p.add_argument("--window", type=int, help="keep the last N periods (rolling window)")
    p.add_argument("--threshold", type=float, default=3.0, help="|z| flagging an effect")
    p.add_argument("--fail-on-drift", action="store_true", help="exit code 3 on drift")
    p.add_argument("--skip-validation", action="store_true")
    p.add_argument("--export", action="store_true", help="export after validation")
    _export_args(p)
    p.set_defaults(func=_refresh)

    p = sub.add_parser("serve", help="HTTP environment server")
    p.add_argument("--spec", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument(
        "--allow-no-token",
        action="store_true",
        help="serve a non-local address without a token (behind an authenticating proxy only)",
    )
    p.add_argument("--max-connections", type=int, default=64)
    _export_args(p)
    p.set_defaults(func=_serve)

    p = sub.add_parser("agentenv", help="AgentEnv environment (optional extra) or task folder")
    p.add_argument("--spec", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
    p.add_argument("--length", type=int, default=14, help="periods per episode")
    p.add_argument("--name", help="environment name (default: causaltwin-<spec>)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18765)
    p.add_argument("--data-dir", default="/data", help="where agent-env stages a load")
    p.add_argument("--episode-seed", type=int, help="start this episode before serving")
    p.add_argument("--scenario", help="its scenario (default: historical)")
    p.add_argument("--write-task", help="write an AgentEnv task folder here, serve nothing")
    p.add_argument("--n-episodes", type=int, default=10, help="tasks in the folder")
    p.add_argument("--pass-score", type=float, help="min_passing_score of the verifier step")
    p.add_argument(
        "--env-demo",
        choices=sorted(DOMAINS),
        help="with --write-task: also the env image, rebuilding this synthetic demo",
    )
    _export_args(p)
    p.set_defaults(func=_agentenv)

    p = sub.add_parser("score", help="grade outputs on exported RFT items")
    p.add_argument("--items", required=True, help="lab/rft.<split>.jsonl")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--predictions", help="JSONL of {id, output_text}")
    group.add_argument("--baseline", choices=BASELINES)
    p.add_argument("--out")
    p.set_defaults(func=_score)

    p = sub.add_parser("evaluate", help="ask a model every RFT item and grade it")
    p.add_argument("--items", required=True, nargs="+", help="lab/rft.<split>.jsonl files")
    p.add_argument("--splits", help="comma-separated splits to keep (default: all)")
    p.add_argument("--model", required=True, help="model identifier of the provider")
    p.add_argument("--out", required=True, help="directory for predictions and the report")
    p.add_argument("--provider", choices=("anthropic",), default="anthropic")
    p.add_argument("--effort", default="high", help="output effort ('' to omit)")
    p.add_argument("--thinking", default="adaptive", help="thinking type ('' to omit)")
    p.add_argument("--max-tokens", type=int, default=32000)
    p.add_argument("--fallbacks", help="server-side fallback mode (off: measure one model)")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--limit", type=int, help="ask at most N new items (smoke test)")
    p.add_argument("--price-in", type=float, help="USD per million input tokens")
    p.add_argument("--price-out", type=float, help="USD per million output tokens")
    p.add_argument("--dry-run", action="store_true", help="estimate the cost, ask nothing")
    p.add_argument("--assume-output-tokens", type=float, default=4000.0)
    p.add_argument("--report-only", action="store_true", help="grade existing predictions")
    p.add_argument("--seed", type=int, default=0, help="bootstrap seed")
    p.set_defaults(func=_evaluate)

    p = sub.add_parser("episodes", help="play whole episodes beside reference policies")
    p.add_argument("--spec", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
    p.add_argument("--out", required=True, help="directory for episodes and the report")
    p.add_argument("--model", required=True, help="model identifier, or 'none': references only")
    p.add_argument("--n-episodes", type=int, default=30)
    p.add_argument("--length", type=int, default=14, help="periods per episode")
    p.add_argument("--regret-horizon", type=int, default=3)
    p.add_argument("--samples", type=int, default=8, help="forecast branches (planner)")
    p.add_argument("--references", help=f"comma-separated, among {','.join(REFERENCES)}")
    p.add_argument("--provider", choices=("anthropic",), default="anthropic")
    p.add_argument("--effort", default="high", help="output effort ('' to omit)")
    p.add_argument("--thinking", default="adaptive", help="thinking type ('' to omit)")
    p.add_argument("--max-tokens", type=int, default=32000)
    p.add_argument("--fallbacks", help="server-side fallback mode (off: measure one model)")
    p.add_argument("--concurrency", type=int, default=4, help="episodes in parallel")
    p.add_argument("--limit", type=int, help="play at most N new episodes (smoke test)")
    p.add_argument("--price-in", type=float, help="USD per million input tokens")
    p.add_argument("--price-out", type=float, help="USD per million output tokens")
    p.add_argument("--dry-run", action="store_true", help="estimate the cost, play nothing")
    p.add_argument("--assume-output-tokens", type=float, default=3000.0, help="per call")
    p.add_argument("--report-only", action="store_true", help="report existing episodes")
    p.add_argument(
        "--disclose-effects",
        action="store_true",
        help="give the model the identified effects (planning without learning the dynamics)",
    )
    _export_args(p)
    p.set_defaults(func=_episodes)

    p = sub.add_parser("multi", help="several agents run the twin, beside reference policies")
    p.add_argument("--spec", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--demo-key", action="store_true", help="public key, synthetic data only")
    p.add_argument("--out", required=True, help="directory for episodes and the report")
    p.add_argument("--model", required=True, help="model identifier, or 'none': references only")
    p.add_argument("--agents", help="comma-separated agents the model plays (default: all)")
    p.add_argument(
        "--others",
        default="forecast_self",
        help=f"policy of the agents the model does not play, among {','.join(MULTI_REFERENCES)}",
    )
    p.add_argument("--n-episodes", type=int, default=30)
    p.add_argument("--length", type=int, default=14, help="periods per episode")
    p.add_argument("--regret-horizon", type=int, default=3)
    p.add_argument("--samples", type=int, default=8, help="forecast branches (planners)")
    p.add_argument("--references", help=f"comma-separated, among {','.join(MULTI_REFERENCES)}")
    p.add_argument("--provider", choices=("anthropic",), default="anthropic")
    p.add_argument("--effort", default="high", help="output effort ('' to omit)")
    p.add_argument("--thinking", default="adaptive", help="thinking type ('' to omit)")
    p.add_argument("--max-tokens", type=int, default=32000)
    p.add_argument("--fallbacks", help="server-side fallback mode (off: measure one model)")
    p.add_argument("--concurrency", type=int, default=4, help="episodes in parallel")
    p.add_argument("--limit", type=int, help="play at most N new episodes (smoke test)")
    p.add_argument("--price-in", type=float, help="USD per million input tokens")
    p.add_argument("--price-out", type=float, help="USD per million output tokens")
    p.add_argument("--dry-run", action="store_true", help="estimate the cost, play nothing")
    p.add_argument("--assume-output-tokens", type=float, default=3000.0, help="per call")
    p.add_argument("--report-only", action="store_true", help="report existing episodes")
    _export_args(p)
    p.set_defaults(func=_multi)

    p = sub.add_parser("bench", help="preregistered bench v4: the four pillars together")
    p.add_argument("--out", required=True, help="campaign folder (one model per folder)")
    p.add_argument("--model", default="none", help="model identifier, or 'none': references")
    p.add_argument("--arms", help=f"comma-separated, among {','.join(BENCH_ARMS)}")
    p.add_argument("--dev", action="store_true", help="development clusters (seeds 0 to 2)")
    p.add_argument("--clusters", help="comma-separated clusters, e.g. A0,B1 (not confirmatory)")
    p.add_argument("--episodes", type=int, help="episodes per cluster (a deviation)")
    p.add_argument("--jobs", type=int, default=1, help="clusters set up in parallel")
    p.add_argument("--concurrency", type=int, default=4, help="model episodes in parallel")
    p.add_argument("--limit", type=int, help="model episodes per arm and cluster (dev only)")
    p.add_argument("--price-in", type=float, help="USD per million input tokens")
    p.add_argument("--price-out", type=float, help="USD per million output tokens")
    p.add_argument("--dry-run", action="store_true", help="estimate the model cost, play nothing")
    p.add_argument("--assume-output-tokens", type=float, default=3000.0, help="per call")
    p.add_argument("--report-only", action="store_true", help="report what is on disk")
    p.set_defaults(func=_bench)

    p = sub.add_parser("demo", help="synthetic enterprise data with a known truth")
    p.add_argument("--workdir", required=True)
    p.add_argument("--domain", choices=sorted(DOMAINS), default="retail")
    _export_args(p)
    p.set_defaults(func=_demo)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
