"""Prospective occupied-ward replay through the shadow HTTP endpoint.

The two-hour pilot's empty wards are replaced by identified existing stays and a
single eligible cleaning bed. Historical background labels exclude all known
patient care. The held-out meter uses the physical shift exclusively after the
three policy choices. A missing forecast always falls back to keeping the mobile.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.operational.joint_history import background_workload_context
from scripts.evaluate_operational_dynamics import average
from scripts.evaluate_shadow_staffing import observation, payload
from services.api.hybrid_app import app

H = 4
UNITS = ("donor", "B", "C")
SKILLS = ("IDE", "AS")
PLANS = ("no_op", "B", "C")
SITES, DAYS, HISTORY_PER_CASE = 12, 12, 12
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
TRAIN = datetime(2026, 1, 1, 8, tzinfo=UTC)
TEST = datetime(2026, 3, 15, 8, tzinfo=UTC)
CASES = ("early_B", "late_B", "early_C", "no_queue", "incompatible", "donor_floor")
ADMISSION_TASK = 20
WAITER = (54, 18)


@dataclass(frozen=True)
class Origin:
    site: int
    case: int
    day: int
    roster: np.ndarray
    residents: tuple[int, int, int]
    # [unit, skill] total prescribed hourly care of all the initially present.
    resident_care: np.ndarray
    receiver: int
    queue: bool
    compatible: bool
    eta: int
    travel: int
    floor: int


@dataclass(frozen=True)
class Shift:
    background: np.ndarray
    present: bool
    finish: int


def origin_for(site, case, day):
    roster = np.array([[2 + site % 2, 1], [1 + site % 2, 1], [1 + site % 3, 1]])
    residents = tuple(int(n + 1) for n in roster[:, 0])
    care = 60 * roster - np.array([[0, 16], [15, 14], [15, 14]])
    care[0, 0] += 15 + site % 4
    return Origin(
        site,
        case,
        day,
        roster,
        residents,
        care,
        2 if case in (2, 4) else 1,
        case != 3,
        case != 4,
        H if case == 1 else 1,
        0 if case == 2 else 1,
        int(roster[0, 0]) + int(case == 5),
    )


def draw(o, rng):
    """One correlated physical shift. The expected finish is a noisy forecast."""
    common = int(rng.integers(0, 2))
    background = rng.integers(0, 9, (3, 2, H)) + 6 * common
    present = bool(rng.random() < 0.86 - 0.21 * common - (o.site % 3) * 0.025)
    error = int(rng.choice([-1, 0, 1], p=[0.12, 0.67, 0.21]))
    return Shift(background, present, max(1, o.eta + error))


def _care(ide, aide):
    return [
        {
            "skill": skill,
            "day_minutes_per_hour": int(amount),
            "night_minutes_per_hour": int(amount),
            "status": "known",
        }
        for skill, amount in zip(SKILLS, (ide, aide), strict=True)
    ]


def request(o, at, history):
    clock = at.isoformat()
    end = (at + H * HOUR).isoformat()
    b = payload(o.site, at, history, o.roster)
    hybrid = b["hybrid"]
    hybrid["horizon_minutes"] = 60 * H
    staff = b["staffing"]
    staff["workload_mode"] = "h24_plus_background"
    origin = staff["origin"]
    origin["hours"] = H
    for scope in origin["units"]:
        scope["minimum_staff"] = {
            "IDE": [o.floor if scope["unit_id"] == "donor" else 1] * H,
            "AS": [1] * H,
        }
    origin["mobiles"][0]["end_hour"] = H
    for plan in staff["plans"]:
        plan["moves"][0]["end_hour"] = H
    staff["travel_hours"] = {"mobile": o.travel}
    hospital = hybrid["hospital_id"]

    def patient(fact):
        key = f"patient:{fact['id']}"
        hybrid["expected_entities"].append(key)
        hybrid["events"].append(
            {
                "hospital_id": hospital,
                "event_id": key,
                "source": "bed-board",
                "event_time": clock,
                "available_at": clock,
                "fact": fact,
            }
        )

    cleaning_bed = f"{UNITS[o.receiver]}-bed-{o.residents[o.receiver]}"
    effect = "cleaning-work"
    since = (at - timedelta(minutes=45)).isoformat()
    b["commitments"] = [
        {
            "hospital_id": hospital,
            "unit_id": "donor",
            "source": "staff-board",
            "resource_id": "mobile",
            "commitment_id": "mobile-order",
            "effect_id": "mobile-shift",
            "kind": "reinforcement",
            "skill": "IDE",
            "status": "confirmed",
            "version": 1,
            "requested_at": clock,
            "event_at": clock,
            "available_at": clock,
            "effective_from": clock,
            "effective_until": end,
            "requested": 1,
            "confirmed": 1,
            "realized": 0,
        },
        {
            "hospital_id": hospital,
            "unit_id": UNITS[o.receiver],
            "source": "cleaning-service",
            "resource_id": cleaning_bed,
            "commitment_id": "cleaning-order",
            "effect_id": effect,
            "kind": "cleaning",
            "status": "in_progress",
            "effect_state": "active",
            "version": 1,
            "requested_at": since,
            "started_at": since,
            "effective_from": since,
            "estimated_end": (at + o.eta * HOUR).isoformat(),
            "event_at": clock,
            "available_at": clock,
            "confirmed": 1,
        },
    ]
    facts = {e["fact"]["id"]: e["fact"] for e in hybrid["events"] if e["fact"]["kind"] == "bed"}
    for unit_index, ward in enumerate(b["wards"]):
        uid = ward["unit_id"]
        obs = ward["observations"]
        for row in tuple(obs):
            if row["kind"] in ("staff_shift", "roster_coverage"):
                row["value"]["end"] = end
            elif row["kind"] == "bed":
                bid = row["subject"]
                idx = int(bid.split("-")[-1])
                f = facts[bid]
                if idx < o.residents[unit_index]:
                    stay = f"p-{uid}-{idx}"
                    f.update(state="occupied", occupant=stay)
                    row["value"]["status"] = "occupied"
                    patient(
                        {
                            "kind": "patient",
                            "id": stay,
                            "status": "admitted",
                            "bed_id": bid,
                            "compatible_units": [uid],
                            "waiting_since": clock,
                            "medically_cleared": False,
                        }
                    )
                    obs += [
                        observation(uid, clock, "stay", stay, {"present": True, "bed_id": bid}),
                        observation(
                            uid, clock, "medical_authorization", stay, {"status": "not_authorized"}
                        ),
                    ]
                    count = o.residents[unit_index]
                    minutes = o.resident_care[unit_index] // count + (
                        idx < o.resident_care[unit_index] % count
                    )
                    for profile in _care(*minutes):
                        obs.append(
                            observation(
                                uid,
                                clock,
                                "care_profile",
                                f"{stay}-{profile['skill']}",
                                {"stay_id": stay, **profile},
                            )
                        )
                elif bid == cleaning_bed:
                    f.update(state="dirty", capabilities=["oxygen"])
                    row.update(obs_id=effect, source="cleaning-service")
                    row["value"] = {
                        "status": "cleaning",
                        "capabilities": ["oxygen"],
                        "cleaning_hours": {"support": [o.eta], "weights": [1]},
                    }
                else:
                    f["state"] = "closed"
                    row["value"]["status"] = "closed"
        if unit_index == o.receiver and o.queue:
            req = ["oxygen" if o.compatible else "isolation"]
            rid = "waiting-patient"
            patient(
                {
                    "kind": "patient",
                    "id": rid,
                    "status": "waiting",
                    "requirements": req,
                    "compatible_units": [uid],
                    "waiting_since": clock,
                }
            )
            obs.append(
                observation(
                    uid,
                    clock,
                    "admission_request",
                    rid,
                    {
                        "expected_arrival": clock,
                        "arrival_delay": {"support": [0], "weights": [1]},
                        "requirements": req,
                        "admission_task_minutes": ADMISSION_TASK,
                        "care": _care(*WAITER),
                    },
                )
            )
    return b


def training(site):
    """One chronological site history; every background label carries its initial cohort time."""
    rng = np.random.default_rng(173210 + site)
    profile = load_profile()
    output = []
    for d in range(HISTORY_PER_CASE * len(CASES)):
        case = d % len(CASES)
        o = origin_for(site, case, d)
        at = TRAIN + d * DAY
        wards = request(o, at, [])["wards"]
        truth = draw(o, rng)
        for ui, ward in enumerate(wards):
            uid = ward["unit_id"]
            snap = build_snapshot(ward["observations"], at, {**profile, "unit_id": uid})
            contexts = [background_workload_context(snap, sk) for sk in SKILLS]
            for h in range(H):
                labels = [
                    ("background_workload", ctx, int(truth.background[ui, k, h]))
                    for k, ctx in enumerate(contexts)
                ]
                if ui == 2:
                    # Some historical systems publish only unseparated, in-unit totals.
                    for k, sk in enumerate(SKILLS):
                        total = int(truth.background[ui, k, h] + o.resident_care[ui, k])
                        if ui == o.receiver and o.queue and o.compatible and h >= truth.finish:
                            total += WAITER[k] + (
                                ADMISSION_TASK if k == 0 and h == truth.finish else 0
                            )
                        labels.append(("workload", "total-" + sk, total))
                if ui == 0:
                    labels.append(("reinforcement", "mobile:confirmed", int(truth.present)))
                for j, (target, ctx, value) in enumerate(labels):
                    start = at + h * HOUR
                    row = {
                        "hospital_id": f"pilot-{site}",
                        "unit_id": uid,
                        "sample_id": f"{uid}-{d}-{h}-{j}",
                        "target": target,
                        "context": ctx,
                        "context_available_at": at.isoformat(),
                        "start": start.isoformat(),
                        "end": (start + HOUR).isoformat(),
                        "available_at": (start + HOUR).isoformat(),
                        "value": value,
                    }
                    if target == "background_workload":
                        row["background_origin"] = at.isoformat()
                    output.append(row)
    assert max(r["available_at"] for r in output) < TEST.isoformat()
    return output


def meter(o, shift):
    """Policy-independent bed timeline and a separate minute balance under each destination."""
    admission = min(H, shift.finish) if o.queue and o.compatible else H
    demand = o.resident_care[:, :, None] + shift.background
    waiting = 0
    if o.queue:
        demand[o.receiver, :, admission:] += np.array(WAITER)[:, None]
        if admission < H:
            demand[o.receiver, 0, admission] += ADMISSION_TASK
        waiting = admission * sum(WAITER) + (ADMISSION_TASK if admission == H else 0)
    cost = np.empty((3, 3), dtype=int)
    breaches = np.zeros(3, dtype=int)
    for plan in range(3):
        available = np.repeat(o.roster[:, :, None], H, axis=2)
        if shift.present:
            first = o.travel if plan else 0
            available[plan, 0, first:] += 1
        cost[plan] = np.maximum(demand - 60 * available, 0).sum(axis=(1, 2))
        cost[plan, o.receiver] += waiting
        breaches[plan] = np.count_nonzero(available[0, 0] < o.floor)
    return cost, breaches


def decide(client, body):
    response = client.post("/hybrid/dynamics/shadow", json=body)
    assert response.status_code == 200, response.text[:1600]
    result = response.json()
    joint = result["network"]
    native = next(
        w for w in result["staffing_no_op"] if w["unit_id"] == body["commitments"][1]["unit_id"]
    )
    assert native["metrics"] is not None, native
    if joint["assessment"] is None:
        return 0, 0, 0.0, None, None, joint["reasons"], native["metrics"]["waiting_patient_hours"]
    plans = {p["plan_id"]: p for p in joint["assessment"]["plans"] if p["admissible"]}
    selected = PLANS.index(joint["assessment"]["selected_plan_id"])
    recep = [0.0]
    for uid in PLANS[1:]:
        recep.append(
            next(u["expected_gain_minutes"] for u in plans[uid]["units"] if u["unit_id"] == uid)
            if uid in plans
            else -np.inf
        )
    return (
        selected,
        int(np.argmax(recep)),
        plans[PLANS[selected]]["expected_gain_minutes"],
        plans[PLANS[selected]]["expected_uncovered_minutes"],
        sorted(plans),
        [],
        native["metrics"]["waiting_patient_hours"],
    )


def evaluate():
    rows = []
    probes = []
    stressed = []
    with TestClient(app) as client:
        for site in range(SITES):
            history = training(site)
            masked = [r for r in history if r["target"] != "reinforcement"]
            rng = np.random.default_rng(931070 + site)
            for day in range(DAYS):
                case = (site + day) % len(CASES)
                o = origin_for(site, case, day)
                # Prespecified feed failures in the second rotation. The outcomes remain evaluable.
                subset = history
                failure = "none"
                if day >= len(CASES) and case == 3:
                    failure = "attendance_feed_unavailable"
                    subset = [r for r in history if r["target"] != "reinforcement"]
                if day >= len(CASES) and case == 4:
                    failure = "only_unattributed_totals_in_one_unit"
                    subset = [
                        r
                        for r in history
                        if not (r["target"] == "background_workload" and r["unit_id"] == "C")
                    ]
                body = request(o, TEST + day * DAY, subset)
                selected, recipient, pred_gain, pred_cost, admissible, reasons, pred_wait = decide(
                    client, body
                )
                if day < len(CASES) and case in (0, 3):
                    late = request(replace(o, eta=H), TEST + day * DAY, subset)
                    after = decide(client, late)
                    assert after[4] is not None and admissible is not None
                    probes.append(
                        {
                            "site": site,
                            "queue": o.queue,
                            "early": PLANS[selected],
                            "late": PLANS[after[0]],
                            "expected_cost_difference": after[3] - pred_cost,
                            "change": selected != after[0],
                        }
                    )
                # Secondary analyses declared after the primary run. The same held-out
                # future will serve all policies and perturbations; choices precede it.
                full = (
                    selected
                    if admissible is not None
                    else decide(client, request(o, TEST + day * DAY, history))[0]
                )
                blind = decide(client, request(o, TEST + day * DAY, masked))
                assert blind[0] == blind[1] == 0 and blind[4] is None
                pressure_choices = []
                for increment in (15, 30):
                    care = o.resident_care.copy()
                    care[0, 0] += increment
                    heavy = replace(o, resident_care=care)
                    answer = decide(client, request(heavy, TEST + day * DAY, subset))
                    pressure_choices.append((increment, heavy, answer))
                shift = draw(o, rng)
                costs, breaches = meter(o, shift)
                totals = costs.sum(axis=1)
                for increment, heavy, answer in pressure_choices:
                    stressed_cost, stressed_breaches = meter(heavy, shift)
                    sel, recipient_only = answer[:2]
                    assert stressed_breaches[sel] <= stressed_breaches[0]
                    total = stressed_cost.sum(axis=1)
                    oracle_cost = total[stressed_breaches <= stressed_breaches[0]].min()
                    stressed.append(
                        {
                            "site": site,
                            "increment": increment,
                            "gain": int(total[0] - total[sel]),
                            "gain_vs_recipient": int(total[recipient_only] - total[sel]),
                            "regret": int(total[sel] - oracle_cost),
                            "donor_harm": int(stressed_cost[sel, 0] - stressed_cost[0, 0]),
                            "choice_changes": int(sel != selected),
                            "answered": answer[4] is not None,
                        }
                    )
                # The oracle knows future demand/attendance and respects the public donor floor.
                # On a shift with absences, a move cannot worsen the existing shortfall.
                valid = breaches <= breaches[0]
                oracle = int(np.min(totals[valid]))
                if admissible is not None:
                    assert selected in range(3) and PLANS[selected] in admissible
                rows.append(
                    {
                        "site": site,
                        "day": day,
                        "case": CASES[case],
                        "failure": failure,
                        "mask_loss_vs_full": int(totals[0] - totals[full]),
                        "mask_donor_relief": int(costs[full, 0] - costs[0, 0]),
                        "selected": PLANS[selected],
                        "recipient": PLANS[recipient],
                        "answered": admissible is not None,
                        "admissible": admissible,
                        "reasons": reasons,
                        "present": shift.present,
                        "travel": o.travel,
                        "gain": int(totals[0] - totals[selected]),
                        "gain_vs_recipient": int(totals[recipient] - totals[selected]),
                        "donor_harm": int(costs[selected, 0] - costs[0, 0]),
                        "regret": int(totals[selected] - oracle),
                        "keep_regret": int(totals[0] - oracle),
                        "recipient_regret": int(totals[recipient] - oracle),
                        "absolute_floor_hours": int(breaches[selected]),
                        "extra_floor_hours": int(breaches[selected] - breaches[0]),
                        "actual_cost": int(totals[selected]),
                        "keep_cost": int(totals[0]),
                        "recipient_cost": int(totals[recipient]),
                        "gain_error": pred_gain - int(totals[0] - totals[selected]),
                        "cost_error": None
                        if pred_cost is None
                        else pred_cost - int(totals[selected]),
                        "waiting_error": pred_wait
                        - (
                            min(H, shift.finish)
                            if o.queue and o.compatible
                            else H
                            if o.queue
                            else 0
                        ),
                    }
                )
    return rows, probes, stressed


def summarize(rows, probes, stressed):
    def macro(field, group=rows):
        return average(
            [np.mean([r[field] for r in group if r["site"] == site]) for site in range(SITES)]
        )

    def stat(group):
        return {
            "n": len(group),
            "answered": sum(r["answered"] for r in group),
            "selected": dict(sorted(Counter(r["selected"] for r in group).items())),
            "gain_vs_keep": round(float(np.mean([r["gain"] for r in group])), 6),
            "gain_vs_recipient": round(float(np.mean([r["gain_vs_recipient"] for r in group])), 6),
            "donor_harm": round(float(np.mean([r["donor_harm"] for r in group])), 6),
            "regret": round(float(np.mean([r["regret"] for r in group])), 6),
        }

    answered = [r for r in rows if r["answered"]]
    unavailable = [r for r in rows if not r["answered"]]
    failures = Counter(r["failure"] for r in unavailable)
    assert all(r["answered"] == (r["failure"] == "none") for r in rows)
    assert all(r["selected"] == r["recipient"] == "no_op" for r in unavailable)
    assert all(r["extra_floor_hours"] == 0 for r in rows)
    assert all(r["regret"] >= 0 for r in rows)
    floor = [r for r in rows if r["case"] == "donor_floor"]
    assert all(r["admissible"] == ["no_op"] for r in floor)
    assert all(r["gain"] == 0 for r in rows if not r["present"])
    assert all(
        not p["change"] and abs(p["expected_cost_difference"]) < 1e-8
        for p in probes
        if not p["queue"]
    )
    assert any(p["change"] for p in probes if p["queue"])
    return {
        "secondary_stress": {
            "design": (
                "Exploratory paired perturbations specified after observing the primary replay. "
                "All 144 origins retain the same independent realized shifts. Mask the entire "
                "historical attendance feed and compare to fully informed choice. Separately "
                "increase donor prescribed IDE care by 15 or 30 minutes per hour in both the "
                "public profiles and the evaluation meter, preserving primary feed failures."
            ),
            "complete_attendance_mask": {
                "n": len(rows),
                "all_fallback": True,
                "lost_network_gain": macro("mask_loss_vs_full"),
                "donor_minutes_relieved": macro("mask_donor_relief"),
                "by_case_lost_gain": {
                    case: round(
                        float(np.mean([r["mask_loss_vs_full"] for r in rows if r["case"] == case])),
                        6,
                    )
                    for case in CASES
                },
            },
            "donor_pressure": {
                str(inc): {
                    "n": len(g),
                    "answers": sum(r["answered"] for r in g),
                    "choice_changes": sum(r["choice_changes"] for r in g),
                    **{
                        k: macro(k, g)
                        for k in ("gain", "gain_vs_recipient", "regret", "donor_harm")
                    },
                }
                for inc in (15, 30)
                if (g := [r for r in stressed if r["increment"] == inc])
            },
        },
        "design": {
            "endpoint": "POST /hybrid/dynamics/shadow",
            "sites": SITES,
            "shifts_per_site": DAYS,
            "forecast_hours": H,
            "units": list(UNITS),
            "skills": list(SKILLS),
            "plans": list(PLANS),
            "history_start": TRAIN.isoformat(),
            "holdout_start": TEST.isoformat(),
            "history_days_per_site": HISTORY_PER_CASE * len(CASES),
            "training_random_seed": "173210 + site",
            "test_random_seed": "931070 + site",
            "target": (
                "All-unit uncovered person-minutes including outstanding care while waiting "
                "and one admission task."
            ),
            "forecast": (
                "Public cleaning ETA, non-informative with respect to actual forecast error "
                "given the regime; named patients carry observed synthetic care profiles; "
                "full-slot mobile attendance and background forecast from synchronous past "
                "blocks."
            ),
            "policies": (
                "Network minimises expected summed loss among admissible plans; recipient-only "
                "maximises the beneficiary's expected gain among those same plans. Keep is the "
                "incumbent on a tie. Both fall back to keep on abstention."
            ),
            "oracle": (
                "Best of three after observing this shift, allowing no additional donor-floor "
                "breach relative to keep; the selected assignment spans the entire shift."
            ),
            "intervals": (
                "Mean and 95% percentile interval on paired site means, fixed 4000 site "
                "resamples; exploratory, unadjusted."
            ),
            "realism": (
                "Six prespecified public regimes, one known waiting request at most, one "
                "active cleaning job, one available mobile, travel zero or one hour; full- "
                "shift attendance and fixed site schedules. Actual finishes differ from "
                "announced ETA."
            ),
            "missing_data": (
                "On two shifts per site the operator has incomplete historical attendance or "
                "only total (unattributed) workload in C; both use keep. Their frequency is "
                "imposed."
            ),
        },
        "all_shifts": stat(rows),
        "paired_intervals": {
            k: macro(k)
            for k in (
                "gain",
                "gain_vs_recipient",
                "donor_harm",
                "regret",
                "keep_regret",
                "recipient_regret",
                "actual_cost",
                "keep_cost",
                "recipient_cost",
            )
        },
        "by_case": {c: stat([r for r in rows if r["case"] == c]) for c in CASES},
        "by_availability": {
            "answered": stat(answered),
            "fallback": stat(unavailable),
            "reasons": dict(sorted(failures.items())),
            "reply_reasons": dict(Counter(reason for r in unavailable for reason in r["reasons"])),
        },
        "by_actual_presence": {
            name: stat([r for r in rows if r["present"] == flag])
            for name, flag in (("present", True), ("absent", False))
        },
        "floor": {
            "public_floor_restricts_loans": len(floor),
            "selected_additional_hours": sum(r["extra_floor_hours"] for r in rows),
            "selected_absolute_hours": sum(r["absolute_floor_hours"] for r in rows),
        },
        "paired_eta_probes": {
            key: {
                "sites": len(group),
                "choice_changes": sum(p["change"] for p in group),
                "mean_late_minus_early_selected_cost": round(
                    float(np.mean([p["expected_cost_difference"] for p in group])), 6
                ),
            }
            for flag, key in ((True, "waiting_compatible"), (False, "no_queue"))
            if (group := [p for p in probes if p["queue"] == flag])
        },
        "forecast_diagnostics": {
            "population": (
                "Cost and gain calibration on answered decisions only. Waiting error on "
                "compatible queues across all origins with an available native H24 forecast; "
                "this equals admission time capped at H4."
            ),
            "mean_predicted_minus_observed_gain": round(
                float(np.mean([r["gain_error"] for r in answered])), 6
            ),
            "mean_predicted_minus_observed_cost": round(
                float(np.mean([r["cost_error"] for r in answered])), 6
            ),
            "mean_absolute_wait_error_hours": round(
                float(
                    np.mean(
                        [
                            abs(r["waiting_error"])
                            for r in rows
                            if r["case"] not in ("incompatible", "no_queue")
                        ]
                    )
                ),
                6,
            ),
        },
        "by_site": [
            {"site": site, **stat([r for r in rows if r["site"] == site])} for site in range(SITES)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    body = json.dumps(summarize(*evaluate()), indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.out:
        args.out.write_text(body)
    else:
        print(body, end="")


if __name__ == "__main__":
    main()
