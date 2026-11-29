"""Prospective synthetic H4 donor-risk replay through the shadow staffing endpoint."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NotRequired, TypedDict

import numpy as np
import numpy.typing as npt
from fastapi.testclient import TestClient

from hospitalos.decision_support.contracts import Skill
from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.operational.joint_history import JointResult, background_workload_context
from scripts import evaluate_occupied_staffing as occupied
from scripts.evaluate_occupied_staffing import (
    DAY,
    HOUR,
    PLANS,
    UNITS,
    H,
    Origin,
    Shift,
)
from services.api.hybrid_app import app

# Frozen before replay. Sites, dates, donor pressure offsets and streams are disjoint.
SITES = {"development": range(20, 24), "validation": range(40, 46), "test": range(80, 92)}
YEAR = {"development": 2024, "validation": 2025, "test": 2026}
MARGINS = {
    "development": (-49, -23, 1, 22),
    "validation": (-54, -30, -3, 26),
    "test": (-61, -35, 4, 31),
}
THRESHOLDS = (-60, -30, -15, 0, 15, float("inf"))
POLICIES = ("keep", "recipient", "margin", "network", "gated_network")
HISTORY_DAYS = 32
RISK_CAP = 0.25


# The earlier replay exports unannotated callables. These are their fixture and meter
# interfaces. Runtime observations and responses are validated by the native models.
class HistoryRow(TypedDict):
    hospital_id: str
    unit_id: str
    sample_id: str
    target: str
    context: str
    context_available_at: str
    start: str
    end: str
    available_at: str
    value: int
    background_origin: NotRequired[str]


class WardBody(TypedDict):
    unit_id: str
    observations: list[dict[str, Any]]


class ShadowBody(TypedDict):
    wards: list[WardBody]
    history: list[HistoryRow]
    staffing: dict[str, Any]


class ValidationRow(TypedDict):
    gains: list[int]
    assignments: list[dict[str, int]]


class ReplayRow(ValidationRow):
    site: int
    case: int
    volatile: int
    missing: bool
    blocks: int
    sd: float
    reason: list[str]
    costs_by_plan_and_unit: list[list[int]]
    donor_margin: float
    donor_harm: list[int]
    risk: dict[int, float]


class Interval(TypedDict):
    estimate: float | None
    ci95: list[float] | None


IntArray = npt.NDArray[np.int64]
Profile = Mapping[str, Any]
SKILLS: tuple[Skill, Skill] = ("IDE", "AS")
make_origin: Callable[[int, int, int], Origin] = occupied.origin_for
request: Callable[[Origin, datetime, list[HistoryRow]], ShadowBody] = occupied.request
meter: Callable[[Origin, Shift], tuple[IntArray, IntArray]] = occupied.meter


def design_origin(split: str, site: int, case: int) -> tuple[Origin, int]:
    pressure, variant = divmod(case % 16, 4)
    volatile, receiver_index = divmod(variant, 2)
    o = make_origin(site, 2 * receiver_index, case)
    residents = (o.residents[0] + volatile, *o.residents[1:])
    care = o.resident_care.copy()
    donor_mean = 23 + site % 3
    # Both regimes have exactly the same mean donor IDE workload and known patient care.
    public_margin = MARGINS[split][pressure] + (site % 5 - 2)
    care[0, 0] = 60 * o.roster[0, 0] - donor_mean - public_margin
    return replace(o, residents=residents, resident_care=care), volatile


def shift_for(o: Origin, volatile: int, rng: np.random.Generator) -> Shift:
    """One physical shift. Higher census changes dispersion at fixed mean, not attendance."""
    sign = int(rng.choice([-1, 1]))
    background = rng.integers(2, 13, size=(3, 2, H))
    background[0, 0] = 23 + o.site % 3 + sign * (18 if volatile else 3)
    present = bool(rng.random() < 0.78 + 0.04 * (o.site % 3))
    return Shift(background, present, o.eta)


def ward_contexts(
    wards: Sequence[WardBody], at: datetime, profile: Profile
) -> dict[tuple[str, Skill], str]:
    contexts = {}
    for ward in wards:
        uid = ward["unit_id"]
        snapshot = build_snapshot(ward["observations"], at, {**profile, "unit_id": uid})
        for skill in SKILLS:
            contexts[uid, skill] = background_workload_context(snapshot, skill)
    return contexts


def history_for(split: str, site: int, profile: Profile) -> list[HistoryRow]:
    history: list[HistoryRow] = []
    rng = np.random.default_rng([75219, site])
    start = datetime(YEAR[split], 11, 1, 8, tzinfo=UTC)
    for day in range(HISTORY_DAYS):
        at = start + day * DAY
        o, volatile = design_origin(split, site, day)
        contexts = ward_contexts(request(o, at, [])["wards"], at, profile)
        realized = shift_for(o, volatile, rng)
        for ui, uid in enumerate(UNITS):
            for h in range(H):
                labels = [
                    (
                        "background_workload",
                        contexts[uid, skill],
                        int(realized.background[ui, k, h]),
                    )
                    for k, skill in enumerate(SKILLS)
                ]
                if uid == UNITS[0]:
                    labels.append(("reinforcement", "mobile:confirmed", int(realized.present)))
                for j, (target, ctx, value) in enumerate(labels):
                    t = at + h * HOUR
                    row: HistoryRow = {
                        "hospital_id": f"pilot-{site}",
                        "unit_id": uid,
                        "sample_id": f"d{day}-{uid}-{h}-{j}",
                        "target": target,
                        "context": ctx,
                        "context_available_at": at.isoformat(),
                        "start": t.isoformat(),
                        "end": (t + HOUR).isoformat(),
                        "available_at": (t + HOUR).isoformat(),
                        "value": value,
                    }
                    if target == "background_workload":
                        row["background_origin"] = at.isoformat()
                    history.append(row)
    return history


def donor_statistics(body: ShadowBody, at: datetime, profile: Profile) -> tuple[float, float]:
    # The simple rule uses only donor data. All samples come from the same civil time
    # and are complete, immutable, one per slot in this controlled data generator.
    ward = next(w for w in body["wards"] if w["unit_id"] == "donor")
    ctx = ward_contexts([ward], at, profile)["donor", "IDE"]
    snap = build_snapshot(ward["observations"], at, {**profile, "unit_id": "donor"})
    # The four evaluated slots all start during daytime with identical care and roster.
    care = sum(p.day_minutes_per_hour for stay in snap.stays for p in stay.care if p.skill == "IDE")
    mobiles = {m["resource_id"] for m in body["staffing"]["origin"]["mobiles"]}
    stationary = sum(s.skill == "IDE" and s.staff_id not in mobiles for s in snap.shifts)
    by_hour: list[list[int]] = [[] for _ in range(H)]
    for r in body["history"]:
        if (
            r["unit_id"] == "donor"
            and r["target"] == "background_workload"
            and r["context"] == ctx
            and datetime.fromisoformat(r["available_at"]) <= at
        ):
            h = (
                datetime.fromisoformat(r["start"]) - datetime.fromisoformat(r["background_origin"])
            ) / HOUR
            by_hour[int(h)].append(r["value"])
    return (
        60 * stationary - care - max(float(np.mean(values)) for values in by_hour),
        float(np.std(by_hour[0])),
    )


@dataclass(frozen=True)
class Decision:
    network: int
    recipient: int
    gated: int
    margin: float
    donor_history_sd: float
    probability: dict[int, float]
    blocks: int
    reasons: tuple[str, ...]


def decide(client: TestClient, body: ShadowBody, at: datetime, profile: Profile) -> Decision:
    result = client.post("/hybrid/dynamics/shadow", json=body)
    if result.status_code != 200:
        raise ValueError(result.text[:1000])
    joint = JointResult.model_validate(result.json()["network"])
    margin, sd = donor_statistics(body, at, profile)
    if joint.assessment is None:
        return Decision(0, 0, 0, margin, sd, {}, joint.historical_blocks, tuple(joint.reasons))
    plans = {PLANS.index(p.plan_id): p for p in joint.assessment.plans if p.admissible}
    recipient_gains = {
        i: next(u.expected_gain_minutes for u in p.units if u.unit_id == PLANS[i])
        for i, p in plans.items()
        if i
    }
    recipient_gains[0] = 0.0
    recipient = max(recipient_gains, key=lambda i: (recipient_gains[i], -i))
    selected = PLANS.index(joint.assessment.selected_plan_id)
    prob = {i: p.probability_worse for i, p in plans.items() if i}
    gated = selected if not selected or prob[selected] <= RISK_CAP else 0
    return Decision(selected, recipient, gated, margin, sd, prob, joint.historical_blocks, ())


def choices(decision: Decision, threshold: float) -> dict[str, int]:
    return {
        "keep": 0,
        "recipient": decision.recipient,
        "margin": decision.recipient if decision.margin >= threshold else 0,
        "network": decision.network,
        "gated_network": decision.gated,
    }


def replay_site(job: tuple[str, int, float]) -> list[ReplayRow]:
    split, site, fixed_threshold = job
    profile = load_profile()
    history = history_for(split, site, profile)
    masked = [r for r in history if r["target"] != "reinforcement"]
    last_receipt = max(datetime.fromisoformat(r["available_at"]) for r in history)
    start = datetime(YEAR[split], 12, 10, 8, tzinfo=UTC)
    assert last_receipt < start
    rows: list[ReplayRow] = []
    with TestClient(app) as client:
        for day in range(16):
            # Rotate combinations over calendar days. Each site covers the complete design.
            case = (day + site) % 16
            o, volatile = design_origin(split, site, case)
            missing = (case - site) % 8 == 0
            at = start + day * DAY
            d = decide(client, request(o, at, masked if missing else history), at, profile)
            assert bool(d.reasons) == missing, (site, case, d.reasons, d.blocks)
            thresholds = THRESHOLDS if split == "validation" else (fixed_threshold,)
            assignments = [choices(d, t) for t in thresholds]
            # Only now measure potential outcomes, using a stream never used by warm-up history.
            actual = shift_for(o, volatile, np.random.default_rng([218593, site, day]))
            cost, breaches = meter(o, actual)
            gain = cost[0].sum() - cost.sum(axis=1)
            assert np.all(breaches == breaches[0])
            if not actual.present:
                assert np.all(gain == 0)
            rows.append(
                {
                    "site": site,
                    "case": case,
                    "volatile": volatile,
                    "missing": missing,
                    "blocks": d.blocks,
                    "sd": d.donor_history_sd,
                    "reason": list(d.reasons),
                    "costs_by_plan_and_unit": cost.tolist(),
                    "donor_margin": d.margin,
                    "gains": gain.tolist(),
                    "donor_harm": (cost[:, 0] - cost[0, 0]).tolist(),
                    "risk": d.probability,
                    "assignments": assignments,
                }
            )
    return rows


def evaluate_split(split: str, threshold: float, workers: int) -> list[ReplayRow]:
    jobs = [(split, site, threshold) for site in SITES[split]]
    if workers == 1:
        return [r for job in jobs for r in replay_site(job)]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return [row for site_rows in pool.map(replay_site, jobs) for row in site_rows]


def selected_threshold(validation: Sequence[ValidationRow]) -> tuple[float, dict[str, float]]:
    means = [
        float(np.mean([r["gains"][r["assignments"][i]["margin"]] for r in validation]))
        for i in range(len(THRESHOLDS))
    ]
    # Break validation ties in favour of keeping the mobile more often.
    index = max(range(len(means)), key=lambda i: (means[i], THRESHOLDS[i]))
    return THRESHOLDS[index], dict(zip(map(str, THRESHOLDS), means, strict=True))


def cluster_interval(
    numerator: Sequence[float], denominator: Sequence[float], draws: IntArray
) -> Interval:
    """Paired site bootstrap of summed numerators divided by summed denominators."""
    n, d = np.asarray(numerator), np.asarray(denominator)
    if not d.sum():
        return {"estimate": None, "ci95": None}
    den = d[draws].sum(axis=1)
    ratios = n[draws].sum(axis=1)[den > 0] / den[den > 0]
    return {
        "estimate": round(float(n.sum() / d.sum()), 5),
        "ci95": np.quantile(ratios, [0.025, 0.975]).round(5).tolist(),
    }


def summarize(rows: list[ReplayRow]) -> dict[str, object]:
    sites = sorted({r["site"] for r in rows})
    groups = [[r for r in rows if r["site"] == site] for site in sites]
    draws = np.random.default_rng(611974).integers(len(sites), size=(4000, len(sites)))

    def estimate(
        field: Callable[[ReplayRow], float], count: Callable[[ReplayRow], float] = lambda _: 1
    ) -> Interval:
        return cluster_interval(
            [sum(field(r) for r in g) for g in groups],
            [sum(count(r) for r in g) for g in groups],
            draws,
        )

    def plan(row: ReplayRow, policy: str) -> int:
        return row["assignments"][0][policy]

    def gains(row: ReplayRow, policy: str) -> int:
        return row["gains"][plan(row, policy)]

    def policy_metrics(policy: str) -> dict[str, object]:

        def loan(r: ReplayRow) -> int:
            return int(bool(plan(r, policy)))

        def harm(r: ReplayRow) -> int:
            return int(gains(r, policy) < 0)

        return {
            "gain_minutes_per_origin": estimate(lambda r: gains(r, policy)),
            "loan_count": sum(loan(r) for r in rows),
            "harmful_loans": sum(harm(r) for r in rows),
            "net_harm_per_loan": estimate(harm, loan),
            "net_harm_per_origin": estimate(harm),
            "added_donor_minutes_per_origin": estimate(lambda r: r["donor_harm"][plan(r, policy)]),
            "local_donor_harm_per_loan": estimate(
                lambda r: int(r["donor_harm"][plan(r, policy)] > 0), loan
            ),
        }

    def regime_risk(volatile: int) -> dict[str, object]:

        def scored(r: ReplayRow) -> int:
            return len(r["risk"]) if r["volatile"] == volatile else 0

        def squared(r: ReplayRow) -> float:
            return (
                sum((p - int(r["gains"][i] < 0)) ** 2 for i, p in r["risk"].items())
                if r["volatile"] == volatile
                else 0.0
            )

        return {
            "scored_loan_forecasts": sum(scored(r) for r in rows),
            "brier": estimate(squared, scored),
            "observed_harm_frequency": estimate(
                lambda r: (
                    sum(r["gains"][i] < 0 for i in r["risk"]) if r["volatile"] == volatile else 0
                ),
                scored,
            ),
            "mean_predicted_risk": estimate(
                lambda r: sum(r["risk"].values()) if r["volatile"] == volatile else 0, scored
            ),
            "historical_donor_sd_minutes": estimate(
                lambda r: r["sd"] if r["volatile"] == volatile else 0,
                lambda r: int(r["volatile"] == volatile),
            ),
        }

    def difference(a: str, b: str) -> Interval:
        return estimate(lambda r: gains(r, a) - gains(r, b))

    return {
        "origins": len(rows),
        "sites": sites,
        "fallback": {
            "count": sum(r["missing"] for r in rows),
            "rate": estimate(lambda r: int(r["missing"])),
            "reasons": dict(Counter(reason for r in rows for reason in r["reason"])),
        },
        "complete_historical_blocks_on_answer": sorted(
            {r["blocks"] for r in rows if not r["missing"]}
        ),
        "policies": {p: policy_metrics(p) for p in POLICIES},
        "paired_gain_differences_minutes_per_origin": {
            f"{a}_minus_{b}": difference(a, b)
            for a, b in (
                ("network", "recipient"),
                ("network", "margin"),
                ("gated_network", "network"),
            )
        },
        "net_risk_all_admissible_loans": {"quiet": regime_risk(0), "volatile": regime_risk(1)},
        "by_site_mean_gain": {
            str(g[0]["site"]): {p: float(np.mean([gains(r, p) for r in g])) for p in POLICIES}
            for g in groups
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    dev = evaluate_split("development", 0, args.workers)
    validation = evaluate_split("validation", 0, args.workers)
    threshold, curve = selected_threshold(validation)
    test = evaluate_split("test", threshold, args.workers)
    result = {
        "protocol": {
            "endpoint": "POST /hybrid/dynamics/shadow",
            "base_revision": "e043f6d",
            "horizon_hours": H,
            "days_per_site": 16,
            "history_days_per_site": HISTORY_DAYS,
            "splits": {s: list(ids) for s, ids in SITES.items()},
            "donor_margin_grid_by_split": MARGINS,
            "site_offset_on_margin": "site % 5 - 2",
            "census_conditioned_donor_sd": [3, 18],
            "mean_background_donor_IDE": "23 + site % 3",
            "historical_and_outcome_seed_namespaces": [75219, 218593],
            "paired_site_bootstrap": {"replicates": 4000, "seed": 611974},
            "scope": "Synthetic three-ward H4 origins, same public ETA and exact cleaning finish, "
            "one mobile, site-local historical warm-up, constant roster and donor floor. "
            "Population losses are uncovered person-minutes across the three wards.",
            "policies": "Recipient uses the endpoint's recipient-unit marginal gain. Margin adds "
            "a threshold on post-loan stationary donor capacity minus known care minus "
            "the largest same-context historical mean hourly donor background. Network "
            "is the endpoint's exact selected plan. Gated network keeps the selected "
            "loan only at modeled probability of negative NETWORK gain <= 0.25. "
            "All forecast-dependent policies keep when unsupported.",
            "risk_denominator": "Brier and frequency include every admissible loan on "
            "answered origins; both counterfactual outcomes observable in simulation.",
        },
        "development_origins": len(dev),
        "validation_origins": len(validation),
        "validation_mean_gain_by_margin_threshold": curve,
        "chosen_margin_threshold": str(threshold),
        "test": summarize(test),
        "test_origins": test,
    }
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
