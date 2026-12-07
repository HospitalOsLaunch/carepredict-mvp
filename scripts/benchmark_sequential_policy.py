"""Bounded CPU development of complete staffing policies through main's engine.

This is not a replay of MAIN-H4-16 or a qualification of clinical operation. The
independent ward evaluator supplies observations and retrospective outcomes only.
All nominations and verification draws come from main's physical simulator with
frozen GraphWorld/readouts. No product endpoint creates a journal or runs this CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO

import numpy as np
import torch

from hospitalos.latent_world.contract import Move, Origin
from hospitalos.latent_world.sequential_contract import DecisionStep, append_step
from hospitalos.latent_world.sequential_risk import (
    RiskStatement,
    SampleProvenance,
    SequentialRiskBudget,
    SequentialRiskLedger,
    StatementOutcomes,
    VerificationBatch,
    content_hash,
    freeze_nomination,
    qualify_selected_plan,
)
from scripts.sequential_calibration import (
    NominationCase,
    apply_calibration,
    crossfit,
    freeze_calibration,
)
from scripts.sequential_data import MECHANISMS, PRESSURES, SequentialWorld, observed
from scripts.sequential_forecast import (
    LOSS_MINUTES,
    RISK_TOLERANCE,
    SUCCESS_MINIMUM,
    Forecasts,
    MainPredictor,
    load_reference,
    refit_readouts,
    seed_for,
    staffing_menu,
    wait_cost,
)
from scripts.sequential_pretraining import ARMS, load_graph

SCHEMA = "hospitalos.sequential-policy.development.v1"
EVENT = "H4-added-wait-patient-minutes-gt-60-by-unit-vs-inherited"
ROOT = Path(__file__).resolve().parents[1]
POLICY_ARMS = (
    "maintain",
    "fixed_initial",
    "replan_raw",
    "natural_calibration",
    "interventional_calibration",
    "robust_interventional_calibration",
    "sequential_verification",
    "no_latent_physical",
    *ARMS,
)


@dataclass(frozen=True)
class Protocol:
    calibration_sites: tuple[int, ...] = tuple(range(30200, 30208))
    evaluate_sites: tuple[int, ...] = tuple(range(30300, 30308))
    decisions: int = 16
    selection_samples: int = 16
    verification_samples: int = 64
    seed: int = 19421
    max_seconds: float = 900.0
    crossfit_folds: int = 4

    def __post_init__(self) -> None:
        for sites, lower, upper in (
            (self.calibration_sites, 30200, 30300),
            (self.evaluate_sites, 30300, 30500),
        ):
            if (
                not sites
                or len(sites) != len(set(sites))
                or any(type(s) is not int or not lower <= s < upper for s in sites)
            ):
                raise ValueError("Use unique, disjoint development site ranges")
        if len(self.calibration_sites) < 8:
            raise ValueError("Cross-fitting needs at least eight calibration sites")
        for value, lower, upper in (
            (self.decisions, 1, 16),
            (self.selection_samples, 8, 256),
            (self.verification_samples, 32, 256),
            (self.crossfit_folds, 2, 8),
        ):
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError("Invalid bounded development protocol")
        if type(self.seed) is not int or self.seed < 0 or not 1 <= self.max_seconds <= 3600:
            raise ValueError("Invalid seed or CPU wall-clock budget")


class ForecastCache:
    """Reuse an identical archived nomination; fresh verification never uses this cache."""

    def __init__(self, protocol: Protocol):
        self.protocol = protocol
        self.entries: dict[str, Forecasts] = {}
        self.nomination_seconds: list[float] = []
        self.verification_seconds: list[float] = []
        self.started = time.perf_counter()

    def check_budget(self) -> None:
        if time.perf_counter() - self.started > self.protocol.max_seconds:
            raise TimeoutError("Declared development CPU wall-clock budget exhausted")

    def predict(
        self,
        predictor: MainPredictor,
        origin: Origin,
        options: tuple[tuple[Move, ...], ...],
    ) -> Forecasts:
        self.check_budget()
        state = origin.model_dump(mode="json")
        key = content_hash(
            [predictor.model_hash, state, [[m.model_dump(mode="json") for m in a] for a in options]]
        )
        if key not in self.entries:
            # Identical visible prefixes get identical selection draws, irrespective
            # of the evaluator mechanism, policy label or later realized future.
            seed = seed_for(self.protocol.seed, "nomination", state)
            start = time.perf_counter()
            self.entries[key] = predictor.forecast(
                origin,
                options,
                samples=self.protocol.selection_samples,
                seed=seed,
            )
            self.nomination_seconds.append(time.perf_counter() - start)
        return self.entries[key]


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def _line(handle: TextIO, value: Any) -> None:
    handle.write(json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n")


def _truth(world: SequentialWorld, action: tuple[Move, ...]) -> dict[str, Any]:
    """Retrospective fixed-plan H4 target; never used to choose the action."""
    origin = world.origin
    delta = wait_cost(origin, world.rollout(action)) - wait_cost(origin, world.rollout(()))
    harmed = bool(np.max(delta) > LOSS_MINUTES)
    return {
        "won": bool(delta.sum() < 0 and not harmed),
        "harmed": harmed,
        "gain": float(-delta.sum()),
        "delta_by_unit": delta.tolist(),
    }


def collect_calibration(
    predictor: MainPredictor,
    cache: ForecastCache,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Matched two-episode corpora; only the second episode's collection policy differs."""
    natural: list[NominationCase] = []
    enriched: list[NominationCase] = []
    protocol = cache.protocol
    for site in protocol.calibration_sites:
        for mechanism in MECHANISMS:
            for episode, exploration in ((0, False), (1, False), (1, True)):
                world = SequentialWorld(
                    site,
                    episode,
                    seed=protocol.seed,
                    mechanism=mechanism,
                    pressure=PRESSURES[site % len(PRESSURES)],
                )
                for tick in range(protocol.decisions):
                    origin = world.origin
                    menu = staffing_menu(origin)
                    f = cache.predict(predictor, origin, menu)
                    # The collector never asks a fitted policy or an outcome to
                    # advance its state. This is training support, not performance.
                    rng = np.random.default_rng(
                        seed_for(protocol.seed, site, episode, tick, "exploration")
                    )
                    execute = (
                        menu[int(rng.integers(1, len(menu)))]
                        if (exploration and len(menu) > 1 and (tick == 0 or rng.random() < 0.65))
                        else ()
                    )
                    if f.selected_index:
                        target = _truth(world, menu[f.selected_index])
                        row = NominationCase(
                            site,
                            world.parent_id,
                            tick,
                            world.prior_actions,
                            mechanism,
                            f.success_probability,
                            f.loss_probability,
                            target["won"],
                            target["harmed"],
                        )
                        if episode == 0 or not exploration:
                            natural.append(row)
                        if episode == 0 or exploration:
                            enriched.append(row)
                    world.step(execute)
                    if np.max(np.abs(world.conservation_error)) > 1e-9:
                        raise ValueError("Calibration environment violated patient conservation")
        cache.entries.clear()
        print(json.dumps({"phase": "calibration", "site": site}), flush=True)
    models = {
        "natural": freeze_calibration(natural),
        "interventional": freeze_calibration(enriched),
    }
    diagnostics = {
        "natural": crossfit(natural, folds=protocol.crossfit_folds),
        "interventional": crossfit(enriched, folds=protocol.crossfit_folds),
        "collection": "two episodes per site/mechanism; one natural plus one differing collection",
        "natural_nominations": len(natural),
        "interventional_nominations": len(enriched),
        "site_support_is_not_local_state_action_support": True,
    }
    cases = {
        "natural": [asdict(r) for r in natural],
        "interventional": [asdict(r) for r in enriched],
    }
    return models, diagnostics, cases


def _provenance(seed: int, n: int, model_hash: str) -> SampleProvenance:
    stream = f"main-scenario-numpy-seed-{seed}"
    return SampleProvenance(stream, tuple(f"{stream}/draw/{i}" for i in range(n)), model_hash)


def verify(
    predictor: MainPredictor,
    cache: ForecastCache,
    origin: Origin,
    action: tuple[Move, ...],
    ledger: SequentialRiskLedger,
    bulletin_id: str,
    tick: int,
    selection_history: Sequence[SampleProvenance],
) -> tuple[bool, SequentialRiskLedger, dict[str, Any]]:
    """Freeze first, then draw one complete independent final-check family."""
    p = cache.protocol
    statements = tuple(
        RiskStatement(w.id, "inherited_commitments", EVENT, RISK_TOLERANCE) for w in origin.wards
    )
    token, ledger = freeze_nomination(
        ledger,
        bulletin_id=bulletin_id,
        step_index=tick,
        plan_hash=content_hash([m.model_dump(mode="json") for m in action]),
        model_hash=predictor.model_hash,
        bulletin_hash=content_hash(origin.model_dump(mode="json")),
        statements=statements,
        fixed_samples=p.verification_samples,
        selection_provenance=selection_history,
    )
    # Journal IDs also identify evaluator-only mechanisms. They must never
    # influence a policy's randomness before its observed prefix diverges.
    seed = seed_for(
        p.seed,
        "final_verification",
        origin.model_dump(mode="json"),
        [m.model_dump(mode="json") for m in action],
        predictor.model_hash,
        tick,
    )
    cache.check_budget()
    started = time.perf_counter()
    fresh = predictor.forecast(origin, ((), action), samples=p.verification_samples, seed=seed)
    delta = fresh.costs[1] - fresh.costs[0]
    outcomes = tuple(
        StatementOutcomes(s.statement_id, tuple(bool(v) for v in delta[:, i] > LOSS_MINUTES))
        for i, s in enumerate(statements)
    )
    batch = VerificationBatch(
        origin.hospital_id,
        ledger.shift_id,
        bulletin_id,
        token.nomination_hash,
        _provenance(seed, p.verification_samples, predictor.model_hash),
        outcomes,
    )
    result, ledger = qualify_selected_plan(token, batch, ledger)
    cache.verification_seconds.append(time.perf_counter() - started)
    return result.within_bound, ledger, asdict(result)


def run_episode(
    world: SequentialWorld,
    *,
    arm: str,
    predictor: MainPredictor,
    cache: ForecastCache,
    calibrations: dict[str, Any],
    decisions_file: TextIO,
    journal_file: TextIO,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run an entire policy; targets are calculated only after a decision is fixed."""
    if arm not in POLICY_ARMS:
        raise ValueError("Unknown frozen policy arm")
    initial = world.origin
    episode_id = f"{world.parent_id}/{world.mechanism}/{world.pressure}/{arm}"
    ledger = SequentialRiskLedger(initial.hospital_id, episode_id, SequentialRiskBudget(0.05, 16))
    journal: tuple[DecisionStep, ...] = ()
    selection_history: list[SampleProvenance] = []
    realized = []
    counts = dict.fromkeys(
        (
            "interventions",
            "nominations",
            "qualified_nominations",
            "calibration_ready",
            "later_nominations",
            "later_calibration_ready",
            "verification_attempts",
            "verification_passed",
            "local_harm_executed",
        ),
        0,
    )
    max_error = 0.0
    for tick in range(cache.protocol.decisions):
        cache.check_budget()
        origin, prior = world.origin, world.prior_actions
        bulletin_id = f"{episode_id}/bulletin/{tick}"
        menu = staffing_menu(origin)
        f: Forecasts | None = None
        calibration: dict[str, Any] | None = None
        verification: dict[str, Any] | None = None
        action: tuple[Move, ...] = ()
        proposed: tuple[Move, ...] = ()
        reason = "continue_inherited_commitments"
        if arm != "maintain" and not (arm == "fixed_initial" and tick > 0):
            f = cache.predict(predictor, origin, menu)
            proposed = menu[f.selected_index]
            selection_history.append(_provenance(f.seed, f.samples, predictor.model_hash))
            if proposed:
                counts["nominations"] += 1
                counts["later_nominations"] += int(prior > 0)
                allowed = f.eligible
                reason = "raw_forecast_gate"
                if arm in {
                    "natural_calibration",
                    "interventional_calibration",
                    "robust_interventional_calibration",
                }:
                    key = "natural" if arm == "natural_calibration" else "interventional"
                    calibration = apply_calibration(
                        calibrations[key], f.success_probability, f.loss_probability, tick, prior
                    )
                    counts["calibration_ready"] += int(calibration["ready"])
                    counts["later_calibration_ready"] += int(calibration["ready"] and prior > 0)
                    allowed = False
                    reason = calibration["reason"]
                    if calibration["ready"]:
                        probs = calibration["p_predictive"]
                        success, risk = probs["success"], probs["loss"]
                        if arm == "robust_interventional_calibration":
                            envelope = calibration["robust_envelope"]
                            success, risk = envelope["success_lower"], envelope["loss_upper"]
                        allowed = (
                            f.gain > 0 and success >= SUCCESS_MINIMUM and risk <= RISK_TOLERANCE
                        )
                        reason = "calibrated_gate"
                counts["qualified_nominations"] += int(allowed)
                if allowed and arm == "sequential_verification":
                    counts["verification_attempts"] += 1
                    allowed, ledger, verification = verify(
                        predictor,
                        cache,
                        origin,
                        proposed,
                        ledger,
                        bulletin_id,
                        tick,
                        selection_history,
                    )
                    counts["verification_passed"] += int(allowed)
                    reason = "fresh_verification_passed" if allowed else "fresh_verification_failed"
                if allowed:
                    action = proposed
                    reason = "accepted/" + reason
        # A diagnostic fork cannot influence the already selected action. In a real
        # service these H4 outcomes would be unavailable at this decision instant.
        target = _truth(world, proposed) if proposed else None
        after = world.step(action)
        counts["interventions"] += int(bool(action))
        counts["local_harm_executed"] += int(
            bool(action) and target is not None and target["harmed"]
        )
        max_error = max(max_error, float(np.max(np.abs(world.conservation_error))))
        if max_error > 1e-9:
            raise ValueError("Realized policy violated patient conservation")
        record = DecisionStep(
            initial.hospital_id,
            episode_id,
            bulletin_id,
            tick,
            predictor.model_hash,
            origin,
            after,
            proposed,
            action,
            action,
            reason,
        )
        journal = append_step(journal, record)
        realized.append(observed(after))
        _line(journal_file, {"fingerprint": record.fingerprint, "step": record.to_dict()})
        _line(
            decisions_file,
            {
                "site": world.site,
                "episode": world.episode,
                "mechanism": world.mechanism,
                "pressure": world.pressure,
                "arm": arm,
                "tick": tick,
                "prior_actions": prior,
                "bulletin_id": bulletin_id,
                "model_hash": predictor.model_hash,
                "proposed": [m.model_dump(mode="json") for m in proposed],
                "executed": bool(action),
                "reason": reason,
                "raw_success": f.success_probability if f else None,
                "raw_loss": f.loss_probability if f else None,
                "predicted_gain": f.gain if f else None,
                "calibration": calibration,
                "verification": verification,
                "retrospective_fixed_plan_H4": target,
            },
        )
    tail_origin = world.origin
    tail = []
    for _ in range(8):
        tail.append(observed(world.step(())))
        max_error = max(max_error, float(np.max(np.abs(world.conservation_error))))
    if max_error > 1e-9:
        raise ValueError("Terminal continuation violated patient conservation")
    row = {
        "site": world.site,
        "episode": world.episode,
        "mechanism": world.mechanism,
        "pressure": world.pressure,
        "arm": arm,
        "guard_wait_by_unit": wait_cost(initial, np.stack(realized)).tolist(),
        "tail_wait_by_unit": wait_cost(tail_origin, np.stack(tail)).tolist(),
        **counts,
        "alpha_spent": ledger.alpha_spent,
        "physics_max_error": max_error,
        "guard_minutes": 30 * cache.protocol.decisions,
        "tail_minutes": 240,
        "journal_hash": content_hash([r.fingerprint for r in journal]),
        "active_commitments_at_guard_end": len(tail_origin.commitments),
    }
    return row, ledger.to_dict()


def build(
    output: Path,
    protocol: Protocol,
    *,
    reference_checkpoint: Path,
    reference_heads: Path,
    pretraining_dir: Path,
) -> dict[str, Any]:
    """Explicit CLI entry point; all artifacts remain outside the product registry."""
    if output.exists():
        raise ValueError("Refuse to replace an existing research campaign")
    output.mkdir(parents=True)
    torch.set_num_threads(1)
    cache = ForecastCache(protocol)
    source_paths = sorted(
        set(ROOT.glob("scripts/*sequential*.py"))
        | set(ROOT.glob("src/hospitalos/latent_world/*.py"))
    )
    sources = {
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths
    }
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "status": "running",
        "protocol": asdict(protocol),
        "protocol_document_sha256": hashlib.sha256(
            (ROOT / "docs/decision_support/SEQUENTIAL_PROTOCOL.md").read_bytes()
        ).hexdigest(),
        "sources": sources,
        "source_hash": content_hash(sources),
        "reference_checkpoint_sha256": hashlib.sha256(
            reference_checkpoint.read_bytes()
        ).hexdigest(),
        "reference_heads_sha256": hashlib.sha256(reference_heads.read_bytes()).hexdigest(),
        "pretraining_manifest_sha256": hashlib.sha256(
            (pretraining_dir / "manifest.json").read_bytes()
        ).hexdigest(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "torch": torch.__version__,
        "reserved_holdout_used": False,
        "promotion_authorized": False,
        "policy_risk_qualified": False,
        "clinical_validation": False,
        "scope": "staffing-only new development environment; not MAIN-H4-16 reproduction",
        "stay_age_proxy": "fixed observed-census proxy 4..8h; no evaluator future information",
        "risk_scope": "H4 local event, simultaneous coverage across at most16 reviews",
        "raw_policy_gate": {
            "success_minimum": SUCCESS_MINIMUM,
            "risk_maximum": RISK_TOLERANCE,
            "minimum_expected_gain_exclusive": 0,
        },
    }
    _write(output / "manifest.json", manifest)
    try:
        reference = load_reference(reference_checkpoint, reference_heads)
        predictors: dict[str, MainPredictor] = {
            "reference": reference,
            "no_latent_physical": MainPredictor(
                reference.net, reference.weights, readout="no_latent"
            ),
        }
        for arm in ARMS:
            cache.check_budget()
            graph = load_graph(pretraining_dir, arm)
            weights = refit_readouts(graph)
            predictors[arm] = MainPredictor(graph, weights)
            _write(output / f"{arm}_readouts.json", weights)
            print(json.dumps({"phase": "refit_readouts", "arm": arm}), flush=True)
        models, calibration_diagnostics, cases = collect_calibration(reference, cache)
        _write(output / "calibrations.json", models)
        _write(output / "calibration_diagnostics.json", calibration_diagnostics)
        _write(output / "calibration_cases.json", cases)
        arms = POLICY_ARMS
        rows: list[dict[str, Any]] = []
        ledgers: list[dict[str, Any]] = []
        with (
            (output / "decisions.jsonl").open("w") as df,
            (output / "journals.jsonl").open("w") as jf,
        ):
            for site in protocol.evaluate_sites:
                for mechanism in MECHANISMS:
                    for arm in arms:
                        predictor = predictors.get(arm, reference)
                        row, ledger = run_episode(
                            SequentialWorld(
                                site,
                                seed=protocol.seed,
                                mechanism=mechanism,
                                pressure=PRESSURES[site % len(PRESSURES)],
                            ),
                            arm=arm,
                            predictor=predictor,
                            cache=cache,
                            calibrations=models,
                            decisions_file=df,
                            journal_file=jf,
                        )
                        rows.append(row)
                        if ledger["verifications"]:
                            ledgers.append(ledger)
                cache.entries.clear()
                _write(output / "episodes.json", rows)
                print(
                    json.dumps({"phase": "evaluate", "site": site, "episodes": len(rows)}),
                    flush=True,
                )
        from scripts.sequential_metrics import summarize

        summary = summarize(rows, bootstrap_seed=seed_for(protocol.seed, "site_bootstrap"))
        _write(output / "summary.json", summary)
        _write(output / "risk_ledgers.json", ledgers)
        timings = {}
        for name, values in (
            ("nomination", cache.nomination_seconds),
            ("verification_including_fresh_draws", cache.verification_seconds),
        ):
            timings[name] = {
                "calls": len(values),
                "total_seconds": sum(values),
                "p50_seconds": float(np.median(values)) if values else None,
                "p95_seconds": float(np.quantile(values, 0.95)) if values else None,
            }
        manifest.update(
            status="completed_development_only",
            models={k: p.model_hash for k, p in predictors.items()},
            elapsed_seconds=time.perf_counter() - cache.started,
            timings=timings,
            episode_rows=len(rows),
            artifacts={
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(output.iterdir())
                if p.is_file() and p.name != "manifest.json"
            },
        )
    except Exception as exc:
        manifest.update(
            status="aborted",
            error=f"{type(exc).__name__}: {exc}",
            elapsed_seconds=time.perf_counter() - cache.started,
        )
        _write(output / "manifest.json", manifest)
        raise
    _write(output / "manifest.json", manifest)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference-checkpoint", type=Path, required=True)
    parser.add_argument("--reference-heads", type=Path, required=True)
    parser.add_argument("--pretraining-dir", type=Path, required=True)
    parser.add_argument(
        "--calibration-sites", default=",".join(map(str, Protocol.calibration_sites))
    )
    parser.add_argument("--evaluate-sites", default=",".join(map(str, Protocol.evaluate_sites)))
    parser.add_argument("--decisions", type=int, default=16)
    parser.add_argument("--selection-samples", type=int, default=16)
    parser.add_argument("--verification-samples", type=int, default=64)
    parser.add_argument("--max-seconds", type=float, default=900)
    parser.add_argument("--seed", type=int, default=19421)
    args = parser.parse_args()
    protocol = Protocol(
        tuple(map(int, args.calibration_sites.split(","))),
        tuple(map(int, args.evaluate_sites.split(","))),
        args.decisions,
        args.selection_samples,
        args.verification_samples,
        args.seed,
        args.max_seconds,
    )
    result = build(
        args.output,
        protocol,
        reference_checkpoint=args.reference_checkpoint,
        reference_heads=args.reference_heads,
        pretraining_dir=args.pretraining_dir,
    )
    print(
        json.dumps(
            {"status": result["status"], "output": str(args.output), "promotion_authorized": False}
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
