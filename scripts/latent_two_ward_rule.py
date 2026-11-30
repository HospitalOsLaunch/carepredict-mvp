"""Frozen, paired evaluation of an H4 nursing loan rule on 64 new synthetic sites."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch
from numpy.typing import NDArray

from hospitalos.latent_world import learning
from hospitalos.latent_world.learning import decode_blob, load_net
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, common_tape, heads, simulate
from scripts.latent_flow_benchmark import make_requests, meter
from scripts.latent_jepa_loan import (
    EXTRA_MINUTES,
    KEEP,
    ORIGINS,
    PREDICTED_RISK_CAP,
    Outcome,
    consequences,
    guarded_choice,
    loan_menu,
    margin_choice,
    staffing_intervals,
)

SITES = range(1600, 1664)
ORIGIN_STREAM = 1911
FUTURES = 4
DONOR_QUEUE_LIMIT = 30.0
PAIR_NONINFERIORITY_MARGIN = 2.0
NAMES = ("keep", "native", "receiver_first", "margin", "two_ward")
ROOT = Path(learning.__file__).parent


@dataclass
class Change:
    """Positive is additional waiting or outstanding care, relative to the paired no-op."""

    pair_wait: Array
    receiver_wait: Array
    donor_wait: Array
    care_peak: Array

    @property
    def donor_event(self) -> NDArray[np.bool_]:
        return (self.donor_wait > DONOR_QUEUE_LIMIT) | (self.care_peak > EXTRA_MINUTES)


def change(outcome: Outcome, keep: Outcome) -> Change:
    pair = outcome.network_wait - keep.network_wait
    receiver = outcome.receiver_wait - keep.receiver_wait
    return Change(pair, receiver, pair - receiver, outcome.donor_peak - keep.donor_peak)


def two_ward_choice(predictions: dict[str, Outcome]) -> str:
    keep = predictions[KEEP]
    best, lowest_change = KEEP, 0.0
    for pid in sorted(predictions):
        if pid == KEEP:
            continue
        effect = change(predictions[pid], keep)
        wait = float(effect.pair_wait.mean())
        if (
            wait < lowest_change
            and effect.receiver_wait.mean() < 0
            and effect.donor_event.mean() <= PREDICTED_RISK_CAP
        ):
            best, lowest_change = pid, wait
    return best


def discussion_case(
    site: int,
    index: int,
    req: ScenarioRequest,
    predictions: dict[str, Outcome],
    native: str,
    candidate: str,
) -> dict[str, Any]:
    """Save only the information available before outcomes are simulated."""
    options = {}
    for pid, plan in predictions.items():
        impact = change(plan, predictions[KEEP])
        options[pid] = {
            "receiver_wait_change": float(impact.receiver_wait.mean()),
            "donor_wait_change": float(impact.donor_wait.mean()),
            "pair_wait_change": float(impact.pair_wait.mean()),
            "care_peak_change": float(impact.care_peak.mean()),
            "donor_event_probability": float(impact.donor_event.mean()),
        }
    _, initial_staff, _ = staffing_intervals(req, ())
    frame = req.origin.history[-1]
    return {
        "site": site,
        "shift_index": index,
        "decision_at": req.origin.at.isoformat(),
        "forecast_seed": req.seed,
        "native": native,
        "two_ward": candidate,
        "wards": [
            {
                "unit": w.id,
                "beds": w.beds,
                "occupied": frame.wards[w.id].occupied,
                "waiting": frame.wards[w.id].waiting,
                "outstanding_care_minutes": frame.wards[w.id].nursing_backlog_minutes,
                "staff_at_decision": float(initial_staff[0, j]),
            }
            for j, w in enumerate(req.origin.wards)
        ],
        "commitments": [m.model_dump() for m in req.origin.decision_commitments()],
        "options": options,
    }


@lru_cache(maxsize=1)
def cockpit() -> GraphWorld:
    return load_net(decode_blob((ROOT / "synthetic_initial.pt").read_bytes())["weights"])


def score_site(site: int) -> dict[str, Any]:
    torch.set_num_threads(1)
    model, weights = cockpit(), heads()
    policies: dict[str, dict[str, float]] = {name: defaultdict(float) for name in NAMES}
    population: Counter[str] = Counter()
    examples: dict[str, Any] = {}
    for i, base in enumerate(make_requests(site, ORIGINS, ORIGIN_STREAM, nodes=2)):
        req = loan_menu(base)
        assert [w.id for w in req.origin.wards] == ["U0", "U1"] and req.origin.lag_minutes == 0
        menu = {KEEP: (), **{p.id: p.moves for p in req.plans}}
        tape = common_tape(req, weights)
        pred = {
            pid: consequences(req, simulate(req, model, moves, weights, tape))
            for pid, moves in menu.items()
        }
        chosen = {
            "keep": KEEP,
            "native": min(menu, key=lambda pid: float(pred[pid].network_wait.mean())),
            "receiver_first": guarded_choice(pred),
            "margin": margin_choice(req),
            "two_ward": two_ward_choice(pred),
        }
        native, candidate = chosen["native"], chosen["two_ward"]
        if native != candidate:
            category = f"decline-{native}" if candidate == KEEP else "retime"
            if category not in examples:
                examples[category] = discussion_case(site, i, req, pred, native, candidate)
        population.update(
            origins=1,
            feasible_origins=int(len(menu) > 1),
            feasible_loan_options=len(menu) - 1,
            inherited_origins=int(bool(req.origin.commitments)),
        )
        # The readout has no access to these outcomes until every policy has committed to its plan.
        seeds = [30_000_000 + 1000 * site + 10 * i + j for j in range(FUTURES)]
        truth = {
            pid: consequences(req, np.stack([meter(req, moves, seed)[0] for seed in seeds], axis=1))
            for pid, moves in menu.items()
        }
        floors = np.array([req.thresholds[w.id].minimum_nurses for w in req.origin.wards])
        for name, pid in chosen.items():
            req.check_plan(menu[pid])
            _, before, after = staffing_intervals(req, menu[pid])
            delta = change(truth[pid], truth[KEEP])
            p = policies[name]
            p[pid] += 1
            p["changed_from_native"] += int(pid != chosen["native"])
            p["floor_breaches"] += int(np.any(after + 1e-9 < np.minimum(before, floors)))
            for field, values in (
                ("receiver_wait", delta.receiver_wait),
                ("donor_wait", delta.donor_wait),
                ("pair_wait", delta.pair_wait),
                ("care_peak", delta.care_peak),
            ):
                p[field] += float(values.sum())
            p["donor_events"] += int(delta.donor_event.sum())
            p["donor_queue_events"] += int(np.sum(delta.donor_wait > DONOR_QUEUE_LIMIT))
            p["donor_care_events"] += int(np.sum(delta.care_peak > EXTRA_MINUTES))
    return {"site": site, **population, "policies": policies, "examples": examples}


def interval(
    numerator: Array, denominator: Array, draws: NDArray[np.int64]
) -> dict[str, float | list[float]] | None:
    """Resample sites, keeping all policies, guards and outcome draws paired within each site."""
    if denominator.sum() == 0:
        return None
    den = denominator[draws].sum(1)
    usable = den > 0
    samples = numerator[draws].sum(1)[usable] / den[usable]
    return {
        "estimate": float(numerator.sum() / denominator.sum()),
        "ci95": np.quantile(samples, [0.025, 0.975]).tolist(),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rng = np.random.default_rng(734)
    draws = rng.integers(len(rows), size=(3000, len(rows)))
    origins = np.asarray([r["origins"] for r in rows], dtype=float)
    feasible = np.asarray([r["feasible_origins"] for r in rows], dtype=float)

    def values(name: str, field: str) -> Array:
        return np.asarray([r["policies"][name].get(field, 0) for r in rows], dtype=float)

    results: dict[str, Any] = {}
    for name in NAMES:
        now, later = values(name, "loan-now"), values(name, "loan-plus-30")
        loans = now + later
        decisions = {
            "now": int(sum(now)),
            "later": int(sum(later)),
            "keep": int(sum(origins - loans)),
            "different_from_native": int(values(name, "changed_from_native").sum()),
            "floor_breaches": int(sum(values(name, "floor_breaches"))),
        }
        changes = {
            field: interval(values(name, field), FUTURES * origins, draws)
            for field in ("receiver_wait", "donor_wait", "pair_wait", "care_peak")
        }
        events = {}
        for event in ("donor_queue_events", "donor_care_events", "donor_events"):
            counts = values(name, event)
            events[event] = {
                "future_outcomes": int(counts.sum()),
                "all": interval(counts, FUTURES * origins, draws),
                "feasible": interval(counts, FUTURES * feasible, draws),
                "on_loan": interval(counts, FUTURES * loans, draws),
            }
        results[name] = {"decisions": decisions, "change_vs_keep": changes, "events": events}

    paired = {
        "pair_wait_minus_native": interval(
            values("two_ward", "pair_wait") - values("native", "pair_wait"),
            FUTURES * origins,
            draws,
        ),
        "donor_event_minus_native_feasible": interval(
            values("two_ward", "donor_events") - values("native", "donor_events"),
            FUTURES * feasible,
            draws,
        ),
    }
    result = results["two_ward"]
    pair_diff = paired["pair_wait_minus_native"]
    risk_diff = paired["donor_event_minus_native_feasible"]
    assert pair_diff is not None and isinstance(pair_diff["ci95"], list)
    gate = {
        "pair_wait_better_than_keep": result["change_vs_keep"]["pair_wait"]["ci95"][1] < 0,
        "pair_wait_noninferior_to_native": pair_diff["ci95"][1] <= PAIR_NONINFERIORITY_MARGIN,
        "donor_event_lower_than_native": bool(
            risk_diff is not None
            and isinstance(risk_diff["ci95"], list)
            and risk_diff["ci95"][1] < 0
        ),
        "receiver_wait_better_than_keep": result["change_vs_keep"]["receiver_wait"]["ci95"][1] < 0,
        "no_additional_floor_breaches": result["decisions"]["floor_breaches"] == 0,
    }
    # Post-study discussion material. Use the first available case per category on distinct
    # sites, selecting the rare timing disagreement first. Outcome values never select a case.
    examples = {}
    used_sites = set()
    for kind in ("retime", "decline-loan-now", "decline-loan-plus-30"):
        for row in rows:
            if row["site"] not in used_sites and kind in row["examples"]:
                examples[kind] = row["examples"][kind]
                used_sites.add(row["site"])
                break
    return {
        "scope": "synthetic H4 decision policies using the same unmodified cockpit model",
        "base_main": "36c1f6abde7d29a3294e212bc403d3606ee952cf",
        "protocol_commit": "c0e7746",
        "files_sha256": {
            f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest()
            for f in ("synthetic_initial.pt", "flow_stay_weights.json")
        },
        "sites": len(rows),
        "origins": int(origins.sum()),
        "feasible_origins": int(feasible.sum()),
        "feasible_loan_options": sum(r["feasible_loan_options"] for r in rows),
        "inherited_origins": sum(r["inherited_origins"] for r in rows),
        "forecast_draws_per_shift": 48,
        "outcome_draws_per_shift": FUTURES,
        "interpretation": (
            "Positive changes are more waiting or outstanding care. Feasible-risk denominators "
            "include all shifts with an admissible loan, regardless of the selected plan."
        ),
        "policies": results,
        "paired_candidate_minus_native": paired,
        "gates": gate,
        "verdict": "GO_SYNTHETIC" if all(gate.values()) else "NO_GO",
        "discussion_cases_after_primary": examples,
        "site_totals": [{k: v for k, v in row.items() if k != "examples"} for row in rows],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        report = summarize(list(pool.map(score_site, SITES)))
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(report["verdict"], report["sites"], report["origins"])


if __name__ == "__main__":
    main()
