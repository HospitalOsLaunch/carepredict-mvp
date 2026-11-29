"""Paired synthetic H4 holdout of placement delays through the shadow HTTP endpoint.

At a site's 12 forecast origins, both arms see the same public queue, beds,
stochastic arrivals, historical background and attendance. Only the distribution
from an available assignment to in-bed installation changes. Issue both forecasts,
then draw one independent physical future and meter all three staffing choices.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeAlias

import numpy as np
import numpy.typing as npt
from fastapi.testclient import TestClient

from hospitalos.decision_support.contracts import Skill
from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.operational.joint_history import background_workload_context
from hospitalos.operational.placement_measurement import (
    PlacementFit,
    PlacementReceipt,
    fit_placement_delays,
)
from scripts.evaluate_occupied_staffing import (
    DAY,
    HOUR,
    PLANS,
    H,
    Origin,
    _care,
    origin_for,
    request,
)
from scripts.evaluate_operational_dynamics import average
from scripts.evaluate_shadow_staffing import observation
from services.api.hybrid_app import app

TRAIN = datetime(2026, 5, 1, 8, tzinfo=UTC)
TEST = datetime(2026, 8, 1, 8, tzinfo=UTC)
FREEZE = TRAIN + 25 * DAY
SITES = tuple(range(30, 40))
CASES = ("no_known", "one", "incompatible", "two_one_bed", "two_two_beds", "two_late_bed")
ARMS = ("instant", "measured")
FUTURE = "unscheduled"
SURPRISE_CARE = (45, 20)
SURPRISE_TASK = 24


# The original H4 experiment supplies these unannotated JSON construction helpers.
# Type their signatures at the shared boundary; the shadow endpoint validates their output.
JsonObject: TypeAlias = dict[str, Any]
Array: TypeAlias = npt.NDArray[np.float64 | np.int64]
IntArray: TypeAlias = npt.NDArray[np.int64]
FloatArray: TypeAlias = npt.NDArray[np.float64]
Meter: TypeAlias = tuple[dict[str, int], IntArray, IntArray, FloatArray, IntArray, Array]
base_origin: Callable[[int, int, int], Origin] = origin_for
base_request: Callable[[Origin, datetime, list[JsonObject]], JsonObject] = request
ward_observation: Callable[[str, str, str, str, JsonObject], JsonObject] = observation
care_profiles: Callable[[int, int], list[JsonObject]] = _care
site_interval: Callable[[list[float]], list[float]] = average
SKILLS: tuple[Skill, Skill] = ("IDE", "AS")


@dataclass(frozen=True)
class Person:
    id: str
    arrived: int
    priority: int
    oxygen_ok: bool
    care: tuple[int, int]
    task: int


@dataclass(frozen=True)
class ShiftSpec:
    base: Origin
    patients: tuple[Person, ...]
    # Ready times after T0 in minutes, in ascending bed-identifier order.
    beds: tuple[int, ...]


@dataclass(frozen=True)
class Truth:
    arrivals: tuple[Person, ...]
    service: dict[str, int]
    background: IntArray
    mobile: bool


def origin(site: int, case: int, day: int) -> ShiftSpec:
    o = base_origin(site, 0, day)
    # The second bed, when usable, is already clean at T0. No current stay departs.
    eta = 2 if case == 5 else 1
    o = replace(o, case=case, eta=eta, receiver=1, queue=False, travel=1)
    counts = (0, 1, 1, 2, 2, 2)
    people = tuple(
        Person(f"known-{i}", -60 + 30 * i, 2 - i, case != 2, (50 - i * 12, 18 + 2 * i), 20)
        for i in range(counts[case])
    )
    return ShiftSpec(o, people, (60 * eta, 0) if case == 4 else (60 * eta,))


def scenario(spec: ShiftSpec, at: datetime, history: list[JsonObject]) -> JsonObject:
    """Everything enumerable here is available before either decision."""
    o = spec.base
    b = base_request(o, at, history)
    clock = at.isoformat()
    hybrid = b["hybrid"]
    hybrid["future"] = {
        "declared_at": clock,
        "arrivals": [
            {
                "id": FUTURE,
                "minute_options": [60, 120],
                "count_options": [0, 0, 1],
                "compatible_units": ["B"],
                "requirements": ["oxygen"],
                "priority": 5,
            }
        ],
    }
    ward = next(w for w in b["wards"] if w["unit_id"] == "B")
    if len(spec.beds) == 2:
        bid = f"B-bed-{o.residents[1] + 1}"
        fact = next(e["fact"] for e in hybrid["events"] if e["event_id"] == f"bed:{bid}")
        fact.update(state="clean", capabilities=["oxygen"])
        bed = next(e for e in ward["observations"] if e["subject"] == bid and e["kind"] == "bed")
        bed["value"].update(status="clean", capabilities=["oxygen"])
    for p in spec.patients:
        req = ["oxygen" if p.oxygen_ok else "isolation"]
        entered = (at + timedelta(minutes=p.arrived)).isoformat()
        key = f"patient:{p.id}"
        hybrid["expected_entities"].append(key)
        hybrid["events"].append(
            {
                "hospital_id": hybrid["hospital_id"],
                "event_id": key,
                "source": "bed-board",
                "event_time": entered,
                "available_at": entered,
                "fact": {
                    "kind": "patient",
                    "id": p.id,
                    "status": "waiting",
                    "requirements": req,
                    "compatible_units": ["B"],
                    "waiting_since": entered,
                    "priority": p.priority,
                },
            }
        )
        ward["observations"].append(
            ward_observation(
                "B",
                entered,
                "admission_request",
                p.id,
                {
                    "expected_arrival": entered,
                    "arrival_delay": {"support": [0], "weights": [1]},
                    "requirements": req,
                    "admission_task_minutes": p.task,
                    "care": care_profiles(*p.care),
                },
            )
        )
    return b


def service_minutes(site: int, rng: np.random.Generator) -> int:
    # Between-site shift in service duration, exact underlying clock in minutes.
    return int(
        rng.choice(
            [20, 80, 140, 205], p=[0.52 - 0.05 * (site % 3), 0.30, 0.13 + 0.05 * (site % 3), 0.05]
        )
    )


def noise(rng: np.random.Generator) -> tuple[IntArray, bool]:
    busy = int(rng.integers(2))
    return rng.integers(0, 7, size=(3, 2, H)) + 4 * busy, bool(rng.random() < 0.87 - 0.1 * busy)


def fit_site(site: int) -> tuple[list[JsonObject], PlacementFit]:
    rows = []
    history: list[JsonObject] = []
    rng = np.random.default_rng(880030 + site)
    profile = load_profile()
    for day in range(24):
        case = day % len(CASES)
        at = TRAIN + day * DAY
        spec = origin(site, case, day)
        background, mobile = noise(rng)
        for i, w in enumerate(scenario(spec, at, [])["wards"]):
            uid = w["unit_id"]
            snap = build_snapshot(w["observations"], at, {**profile, "unit_id": uid})
            for h in range(H):
                start = at + h * HOUR
                labels = [
                    (
                        "background_workload",
                        background_workload_context(
                            snap, sk, exclude_future_batches=(FUTURE,) if uid == "B" else ()
                        ),
                        int(background[i, k, h]),
                    )
                    for k, sk in enumerate(SKILLS)
                ]
                if uid == "donor":
                    labels.append(("reinforcement", "mobile:confirmed", int(mobile)))
                for j, (target, context, value) in enumerate(labels):
                    row = {
                        "hospital_id": f"pilot-{site}",
                        "unit_id": uid,
                        "sample_id": f"{uid}-{day}-{h}-{j}",
                        "target": target,
                        "context": context,
                        "context_available_at": at.isoformat(),
                        "start": start.isoformat(),
                        "end": (start + HOUR).isoformat(),
                        "available_at": (start + HOUR).isoformat(),
                        "value": value,
                    }
                    if target == "background_workload":
                        row["background_origin"] = at.isoformat()
                    history.append(row)
        for j in range(3):
            # Vacant bed can wait for a request or a team. Report full service follow-up,
            # independent of duration; all these historical receipts close before issuance.
            bed = at + j * 4 * HOUR
            req = bed + timedelta(minutes=int(rng.integers(-45, 91)))
            assigned = max(bed, req) + timedelta(minutes=int(rng.integers(0, 46)))
            installed = assigned + timedelta(minutes=service_minutes(site, rng))
            rows.append(
                PlacementReceipt(
                    hospital_id=f"pilot-{site}",
                    unit_id="B",
                    bed_id=f"B-bed-{j}",
                    cycle_id=f"{day}-{j}",
                    request_id=f"prior-{day}-{j}",
                    source="synthetic-bedside-clock",
                    bed_ready_at=bed,
                    request_ready_at=req,
                    assigned_at=assigned,
                    installed_at=installed,
                    observed_through=installed,
                    available_at=installed + timedelta(minutes=15),
                )
            )
    assert max(r.available_at for r in rows) < TEST
    assert max(r["available_at"] for r in history) < TEST.isoformat()
    return history, fit_placement_delays(
        rows, unit_id="B", hospital_id=f"pilot-{site}", as_of=FREEZE, horizon_minutes=H * 60
    )


def public_placement(
    support: Sequence[int], weights: Sequence[float], *, valid_horizon_minutes: int = 60 * H
) -> JsonObject:
    return {
        "source": "synthetic-bedside-clock",
        "available_at": FREEZE.isoformat(),
        "wards": [
            {
                "unit_id": "B",
                "delay_minutes": {
                    "support": list(support),
                    "weights": list(weights),
                    "valid_horizon_minutes": valid_horizon_minutes,
                },
                "parallel_slots": 1,
            }
        ],
        "future_care": [
            {
                "batch_id": FUTURE,
                "care": care_profiles(*SURPRISE_CARE),
                "admission_task_minutes": SURPRISE_TASK,
            }
        ],
    }


def draw(spec: ShiftSpec, rng: np.random.Generator) -> Truth:
    arrivals = list(spec.patients)
    if rng.random() < 1 / 3:
        arrivals.append(
            Person(
                "future-actual", int(rng.choice([60, 120])), 5, True, SURPRISE_CARE, SURPRISE_TASK
            )
        )
    service = {p.id: service_minutes(spec.base.site, rng) for p in arrivals}
    background, mobile = noise(rng)
    return Truth(tuple(arrivals), service, background, mobile)


def installations(spec: ShiftSpec, truth: Truth) -> dict[str, int]:
    """Independent event-time clock. Bed is reserved irreversibly at dispatch."""
    remaining = set(range(len(spec.beds)))
    installed: dict[str, int] = {}
    clock = 0
    while remaining and clock < 60 * H:
        ready = [i for i in remaining if spec.beds[i] <= clock]
        queue = [
            p
            for p in truth.arrivals
            if p.id not in installed and p.oxygen_ok and p.arrived <= clock
        ]
        if ready and queue:
            remaining.remove(min(ready))
            winner = min(queue, key=lambda p: (-p.priority, p.arrived, p.id))
            clock += truth.service[winner.id]
            installed[winner.id] = clock
        else:
            future = [
                t
                for t in [*(spec.beds[i] for i in remaining), *(p.arrived for p in truth.arrivals)]
                if t > clock
            ]
            if not future:
                break
            clock = min(future)
    return installed


def meter(spec: ShiftSpec, truth: Truth) -> Meter:
    """Reconstruct outcomes for every policy with no access to forecast paths."""
    ends = installations(spec, truth)
    o = spec.base
    admissions = np.zeros(H, dtype=int)
    care = np.repeat(o.resident_care[:, :, None], H, axis=2)
    continuous_care = care[1].astype(float)
    waiting = np.zeros(H, dtype=int)
    for p in truth.arrivals:
        when = ends.get(p.id, 60 * H)
        h_end = min(H, (when + 59) // 60)
        h_start = max(0, (p.arrived + 59) // 60)
        for h in range(h_start, h_end):
            waiting[h] += sum(p.care)
        if h_start < H and h_end == H:
            waiting[-1] += p.task
        if h_end < H:
            admissions[h_end] += 1
            care[1, :, h_end:] += np.asarray(p.care)[:, None]
            care[1, 0, h_end] += p.task
        for h in range(H):
            active_minutes = max(0, min(60, 60 * (h + 1) - when))
            continuous_care[:, h] += np.asarray(p.care) * (active_minutes / 60)
        if when < 60 * H:
            continuous_care[0, when // 60] += p.task

    total = plan_costs(o, truth, care, waiting.sum())
    return ends, admissions, care[1], continuous_care, waiting, total


def plan_costs(o: Origin, truth: Truth, care: Array, waiting: float | np.int64) -> Array:
    total = []
    for destination in range(3):
        staff = np.repeat(o.roster[:, :, None], H, axis=2)
        if truth.mobile:
            staff[destination, 0, (o.travel if destination else 0) :] += 1
        total.append(np.maximum(care + truth.background - 60 * staff, 0).sum() + waiting)
    return np.asarray(total)


def physical_costs(
    spec: ShiftSpec, truth: Truth, ends: dict[str, int], receiver_care: FloatArray
) -> Array:
    care = np.repeat(spec.base.resident_care[:, :, None], H, axis=2).astype(float)
    care[1] = receiver_care
    waiting = 0.0
    for p in truth.arrivals:
        if p.arrived >= 60 * H:
            continue
        end = min(ends.get(p.id, 60 * H), 60 * H)
        waiting += sum(p.care) * (end - max(0, p.arrived)) / 60
        if end == 60 * H:
            waiting += p.task
    return plan_costs(spec.base, truth, care, waiting)


@dataclass(frozen=True)
class Forecast:
    selected: int
    decision_answer: bool
    workload_answer: bool
    cdf: dict[str, FloatArray]
    admissions: Array
    care: Array
    waiting: Array
    reasons: tuple[str, ...]


def issue(client: TestClient, b: JsonObject, spec: ShiftSpec, law: JsonObject) -> Forecast:
    response = client.post("/hybrid/dynamics/shadow", json={**b, "placement": law})
    if response.status_code != 200:
        raise RuntimeError(
            f"Shadow request rejected: {response.status_code} {response.text[:1200]}"
        )
    result = response.json()
    ward = next(w for w in result["staffing_no_op"] if w["unit_id"] == "B")
    net = result["network"]
    scored = net["assessment"]
    uid = "B"
    patient = {r["request_id"]: np.asarray(r["admission_cdf"]) for r in (ward["placement"] or [])}
    known = {p.id for p in spec.patients}
    assert set(patient) <= known
    for cdf in patient.values():
        assert cdf.shape == (H,) and np.all(np.diff(cdf) >= 0) and np.all((cdf >= 0) & (cdf <= 1))
    native = next((r for r in net["patient_workload"] if r["unit_id"] == uid), None)
    # Registry-only fallback available before any outcomes, with full-coverage metrics.
    admissions = np.zeros(H)
    care = np.repeat(spec.base.resident_care[1, :, None], H, axis=1)
    waiting = np.repeat(sum(sum(p.care) for p in spec.patients), H)
    waiting[-1] += sum(p.task for p in spec.patients)
    if native:
        admissions = np.asarray(native["expected_admissions"])
        care = np.asarray([native["expected_in_unit_minutes"][sk] for sk in SKILLS])
        waiting = np.asarray(native["expected_uncovered_waiting_minutes"])
    if scored:
        plan = scored["selected_plan_id"]
        assert any(r["admissible"] and r["plan_id"] == plan for r in scored["plans"])
    return Forecast(
        PLANS.index(scored["selected_plan_id"]) if scored else 0,
        bool(scored),
        bool(native),
        patient,
        admissions,
        care,
        waiting,
        tuple(sorted(set(ward["reasons"] + net["reasons"]))),
    )


def scores(spec: ShiftSpec, truth: Truth, measured: Meter, forecast: Forecast) -> JsonObject:
    ends, admissions, care, continuous, waiting, costs = measured
    physical = physical_costs(spec, truth, ends, continuous)
    known = []
    for p in spec.patients:
        cdf = forecast.cdf.get(p.id, np.zeros(H))
        at = min(60 * H, ends.get(p.id, 60 * H))
        obs = (at <= np.arange(H) * 60).astype(int)
        err = cdf - obs
        pred_hour = float((1 - cdf).sum())
        known.append(
            {
                "id": p.id,
                "answered": p.id in forecast.cdf,
                "rps": float(np.mean(err**2)),
                "mae_capped_h": abs(pred_hour - (at + 59) // 60),
                "mae_capped_physical_min": abs(60 * pred_hour - at),
                "brier_last_slot": float(err[-1] ** 2),
                "bias_last_slot": float(err[-1]),
                "forecast_cdf": cdf.tolist(),
                "observed_cdf": obs.tolist(),
                "observed_capped_min": at,
                "uninstalled_at_physical_H4": p.id not in ends or ends[p.id] >= H * 60,
            }
        )
    return {
        "known": known,
        "decision_answer": forecast.decision_answer,
        "workload_answer": forecast.workload_answer,
        "reasons": forecast.reasons,
        "selected": PLANS[forecast.selected],
        "admissions_mae": float(np.abs(forecast.admissions - admissions).mean()),
        "admissions_bias": float((forecast.admissions - admissions).mean()),
        "IDE_mae": float(np.abs(forecast.care[0] - care[0]).mean()),
        "AS_mae": float(np.abs(forecast.care[1] - care[1]).mean()),
        "IDE_mae_physical": float(np.abs(forecast.care[0] - continuous[0]).mean()),
        "AS_mae_physical": float(np.abs(forecast.care[1] - continuous[1]).mean()),
        "IDE_bias": float((forecast.care[0] - care[0]).mean()),
        "AS_bias": float((forecast.care[1] - care[1]).mean()),
        "waiting_mae": float(np.abs(forecast.waiting - waiting).mean()),
        "gain_vs_keep": int(costs[0] - costs[forecast.selected]),
        "regret": int(costs[forecast.selected] - costs.min()),
        "physical_regret": float(physical[forecast.selected] - physical.min()),
        "physical_gain_vs_keep": float(physical[0] - physical[forecast.selected]),
    }


def evaluate(
    sites: Sequence[int] = SITES, days: int = 12
) -> tuple[list[JsonObject], list[JsonObject]]:
    rows: list[JsonObject] = []
    fitted: list[JsonObject] = []
    with TestClient(app) as client:
        for site in sites:
            history, fit = fit_site(site)
            fitted.append({"site": site, **fit.model_dump()})
            for day in range(days):
                case = (day + site) % len(CASES)
                spec = origin(site, case, day)
                b = scenario(spec, TEST + day * DAY, history)
                # Expectations and choice are fixed before the independent draw.
                forecasts = [
                    issue(
                        client,
                        b,
                        spec,
                        public_placement(
                            support, weights, valid_horizon_minutes=fit.horizon_minutes
                        ),
                    )
                    for support, weights in [([0], [1]), (fit.support, fit.weights)]
                ]
                rng = np.random.default_rng(np.random.SeedSequence([783501, site, day]))
                truth = draw(spec, rng)
                measured = meter(spec, truth)
                ends = measured[0]
                rows.append(
                    {
                        "site": site,
                        "day": day,
                        "case": CASES[case],
                        "surprises": len(truth.arrivals) - len(spec.patients),
                        "entered": len(truth.arrivals),
                        "installed_physical": sum(at < 60 * H for at in ends.values()),
                        "installed_grid": int(measured[1].sum()),
                        **{
                            arm: scores(spec, truth, measured, fc)
                            for arm, fc in zip(ARMS, forecasts, strict=True)
                        },
                    }
                )
    return rows, fitted


def summarize(rows: list[JsonObject], fitted: list[JsonObject]) -> JsonObject:
    known_fields = (
        "rps",
        "mae_capped_h",
        "mae_capped_physical_min",
        "brier_last_slot",
        "bias_last_slot",
    )
    shift_fields = (
        "admissions_mae",
        "admissions_bias",
        "IDE_mae",
        "AS_mae",
        "IDE_bias",
        "AS_bias",
        "IDE_mae_physical",
        "AS_mae_physical",
        "waiting_mae",
        "gain_vs_keep",
        "regret",
    )
    sites = sorted({r["site"] for r in rows})

    def pairs(field: str, patient: bool, sample: list[JsonObject]) -> dict[str, list[float]]:
        out: dict[str, list[float]] = {name: [] for name in (*ARMS, "measured_minus_instant")}
        for site in sites:
            arms = []
            for arm in ARMS:
                rr = [r[arm] for r in sample if r["site"] == site]
                values = (
                    [p[field] for r in rr for p in r["known"]]
                    if patient
                    else [r[field] for r in rr]
                )
                if values:
                    arms.append(float(np.mean(values)))
            if arms:
                for name, x in zip(out, [*arms, arms[1] - arms[0]], strict=True):
                    out[name].append(x)
        return {name: site_interval(v) for name, v in out.items() if v}

    report = {
        "protocol": {
            "population": (
                "10 new synthetic sites, 12 held-out H4 shifts per site; no clinical observations."
            ),
            "endpoint": "/hybrid/dynamics/shadow",
            "cohorts": CASES,
            "forecast_origin": TEST.isoformat(),
            "training_freeze": FREEZE.isoformat(),
            "seeds": (
                "numpy.SeedSequence([783501,site,day]) held-out, fitted historical RNG "
                "880030+site; native policy seeds per UNIT_PROFILE"
            ),
            "comparison": (
                "Same public future arrival hypothesis, care, dispatch priority, transport "
                "slot and admission constraints. Instant point law vs site-fitted "
                "transport/placement service clock. No refit on holdout."
            ),
            "inputs": (
                "No identities of surprise patients or future clocks at issuance. One known "
                "cleaning ETA per shift, exact in this synthetic design. Closed beds never "
                "admit. No discharge among prevalent cohort."
            ),
            "estimands": (
                "Known requests: normalized discrete RPS = mean_h(F(h)-1{T<=60h})^2, h=0..3. "
                "MAE of expected capped admission hour vs grid-ceiling capped at 4; MAE in "
                "minutes vs continuous T capped at 240. Include every known request incl. "
                "incompatible or still waiting."
            ),
            "grid": (
                "H4 demand and admissions use next whole-hour grid (hours 0..3). Last-slot "
                "Brier is admission by 180 minutes, not by 240 minutes. Minute sensitivity "
                "integrates actual in-unit nursing minutes and books admission task at "
                "physical arrival."
            ),
            "cost": (
                "Total all-ward hourly uncovered IDE and AS minutes plus pre-admission patient "
                "care and the remaining admission task of each actually-arrived patient "
                "pending at H4. All 3 choices satisfy the declared donor floor. Staffing "
                "changes coverage only."
            ),
            "uncertainty": (
                "Equal weight per site, paired across 12 shifts. 95% percentile intervals from "
                "fixed-seed site bootstrap. Known patient estimands first average patients "
                "within each site. Four policy seeds per scenario; these intervals condition on "
                "those seeds. No adjustment for multiplicity."
            ),
            "fallback": (
                "When a native response is missing, keep mobile, presume no admissions and "
                "persistence of origin resident workload; all known patients wait through H4. "
                "Report output support independently."
            ),
        },
        "counts": {
            "sites": len(sites),
            "shifts": len(rows),
            "zero_known_shifts": sum(not r["instant"]["known"] for r in rows),
            "known_patients": sum(len(r["instant"]["known"]) for r in rows),
            "known_uninstalled_at_physical_H4": sum(
                p["uninstalled_at_physical_H4"] for r in rows for p in r["instant"]["known"]
            ),
            **{
                k: sum(r[k] for r in rows)
                for k in ("surprises", "entered", "installed_physical", "installed_grid")
            },
        },
        "support": {
            arm: {
                "known_cdf": sum(p["answered"] for r in rows for p in r[arm]["known"]),
                "network_patient_workload": sum(r[arm]["workload_answer"] for r in rows),
                "decisions": sum(r[arm]["decision_answer"] for r in rows),
                "reasons": dict(Counter(s for r in rows for s in r[arm]["reasons"])),
                "choices": dict(sorted(Counter(r[arm]["selected"] for r in rows).items())),
            }
            for arm in ARMS
        },
        "known_patients": {f: pairs(f, True, rows) for f in known_fields},
        "all_shifts_including_no_arrival": {f: pairs(f, False, rows) for f in shift_fields},
        "post_primary_physical_decision_cost": {
            "design": (
                "Exploratory after the primary replay. Keep the same issued decisions and futures. "
                "Prorate care from actual minute in bed, integrate waiting up to actual "
                "installation, and book the task once on physical admission or at the horizon. "
                "Coverage and positive shortfall are still evaluated hourly."
            ),
            **{f: pairs(f, False, rows) for f in ("physical_regret", "physical_gain_vs_keep")},
        },
        "conditional_on_realized_surprise": {
            str(k): {
                "shifts": len(sample),
                **{f: pairs(f, False, sample) for f in ("admissions_mae", "IDE_mae", "regret")},
            }
            for k in (0, 1)
            if (sample := [r for r in rows if r["surprises"] == k])
        },
        "by_regime": {
            name: {
                "n": len(sample),
                "rps": pairs("rps", True, sample),
                "admissions_mae": pairs("admissions_mae", False, sample),
                "regret": pairs("regret", False, sample),
            }
            for name in CASES
            if (sample := [r for r in rows if r["case"] == name])
        },
        "historical_fits": fitted,
        "decisions_changed": sum(
            r["instant"]["selected"] != r["measured"]["selected"] for r in rows
        ),
    }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    shifts, laws = evaluate()
    args.output.write_text(json.dumps(summarize(shifts, laws), indent=2) + "\n")
