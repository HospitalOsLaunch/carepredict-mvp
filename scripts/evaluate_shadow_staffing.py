"""Prospective synthetic staffing replay through POST /hybrid/dynamics/shadow.

Run from the repository with PYTHONPATH=src:. python scripts/evaluate_shadow_staffing.py.
Only the independent outcome meter sees the held-out shift, after both policies choose.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.operational.joint_history import workload_context
from scripts.evaluate_operational_dynamics import average
from services.api.hybrid_app import app

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
TRAIN = datetime(2026, 1, 1, 8, tzinfo=UTC)
TEST = datetime(2026, 2, 1, 8, tzinfo=UTC)
HOURS = 2
HISTORY_DAYS = 12
TEST_DAYS = 8
UNITS = ("donor", "B", "C")
SKILLS = ("IDE", "AS")
PLANS = ("no_op", "B", "C")
SITES = range(6)


def draw_shift(rng, site, roster):
    """Generate correlated unit demand and attendance under a shared staffing shock."""
    priorities = np.full(3, 0.15)
    priorities[site % 3] = 0.70
    busy = rng.choice(3, p=priorities)
    system_shock = rng.random() < 0.25
    attendance = bool(rng.random() < (0.45 if system_shock else 0.87))
    # Increments relative to stationary capacity; identical physical futures for every plan.
    delta = rng.integers(-20, 25, (3, 2, HOURS))
    delta[:, 0, :] += 18 + 18 * system_shock
    delta[busy, 0, :] += 66
    delta[:, 1, :] += 5 * system_shock
    return np.maximum(0, 60 * roster[:, :, None] + delta), attendance


def records(site, roster):
    rng = np.random.default_rng(83000 + site)
    output = []
    profile = load_profile()
    for day in range(HISTORY_DAYS):
        base = TRAIN + day * DAY
        # Derive stratum labels from this historical shift's timestamped public origin.
        # The context encoder sees neither workload labels nor the realized attendance.
        contexts = {}
        for ward in payload(site, base, [], roster)["wards"]:
            uid = ward["unit_id"]
            snapshot = build_snapshot(ward["observations"], base, {**profile, "unit_id": uid})
            for skill in SKILLS:
                contexts[uid, skill] = workload_context(snapshot, skill)
        demand, attends = draw_shift(rng, site, roster)
        for h in range(HOURS):
            start = base + h * HOUR
            values = [
                (u, "workload", contexts[u, sk], int(demand[i, j, h]))
                for i, u in enumerate(UNITS)
                for j, sk in enumerate(SKILLS)
            ]
            values.append(("donor", "reinforcement", "mobile", int(attends)))
            for unit, target, context, value in values:
                output.append(
                    {
                        "hospital_id": f"pilot-{site}",
                        "unit_id": unit,
                        "sample_id": f"{day}-{h}-{context}",
                        "target": target,
                        "start": start.isoformat(),
                        "end": (start + HOUR).isoformat(),
                        "available_at": (start + HOUR).isoformat(),
                        "value": value,
                        "context": context,
                        "context_available_at": base.isoformat(),
                    }
                )
    return output


def observation(unit, clock, kind, subject, value):
    return {
        "kind": kind,
        "subject": subject,
        "obs_id": f"{unit}-{kind}-{subject}",
        "source": "staff-board",
        "event_time": clock,
        "available_at": clock,
        "value": value,
    }


def payload(site, at, history, roster):
    hospital = f"pilot-{site}"
    clock = at.isoformat()
    window = {"start": clock, "end": (at + HOURS * HOUR).isoformat()}
    beds = [int(2 + row.sum()) for row in roster]
    events, wards = [], []
    for i, u in enumerate(UNITS):
        facts = [{"kind": "unit", "id": u, "staffed_beds": beds[i], "cleaning_teams": 1}]
        observations = []

        for b in range(beds[i]):
            bed = f"{u}-bed-{b}"
            facts.append({"kind": "bed", "id": bed, "state": "clean", "unit_id": u})
            observations.append(observation(u, clock, "bed", bed, {"status": "clean"}))
        for j, sk in enumerate(SKILLS):
            observations.append(
                observation(u, clock, "roster_coverage", sk, {"skill": sk, **window})
            )
            names = [f"{u}-{sk}-{n}" for n in range(roster[i, j])]
            if u == "donor" and sk == "IDE":
                names.append("mobile")
            for name in names:
                observations.append(
                    observation(
                        u,
                        clock,
                        "staff_shift",
                        name,
                        {"skill": sk, "status": "scheduled", **window},
                    )
                )
        for fact in facts:
            events.append(
                {
                    "hospital_id": hospital,
                    "event_id": f"{fact['kind']}:{fact['id']}",
                    "source": "bed-board",
                    "event_time": clock,
                    "available_at": clock,
                    "fact": fact,
                }
            )
        wards.append({"hospital_id": hospital, "unit_id": u, "observations": observations})
    units = [
        {"unit_id": u, "reference_beds": b, "minimum_staff": {"IDE": [1, 1], "AS": [1, 1]}}
        for u, b in zip(UNITS, beds, strict=True)
    ]
    assignment = {"resource_id": "mobile", "start_hour": 0, "end_hour": HOURS}
    return {
        "hybrid": {
            "hospital_id": hospital,
            "at": clock,
            "expected_entities": [e["event_id"] for e in events],
            "events": events,
            "horizon_minutes": HOURS * 60,
            "scenarios": 1,
        },
        "wards": wards,
        "history": history,
        "min_samples": 3,
        "staffing": {
            "origin": {
                "as_of": clock,
                "hours": HOURS,
                "units": units,
                "mobiles": [
                    dict(**assignment, skill="IDE", home_unit="donor", eligible_units=list(UNITS))
                ],
            },
            "plans": [
                {"plan_id": u, "moves": [dict(**assignment, from_unit="donor", to_unit=u)]}
                for u in UNITS[1:]
            ],
            "travel_hours": {"mobile": 0},
        },
    }


def observed_costs(demand, roster, attends):
    """Independent measured synthetic minute balance; plans only change one IDE position."""
    total = []
    for destination in range(3):
        available = roster.copy()
        available[destination, 0] += int(attends)
        total.append(np.maximum(0, demand - 60 * available[:, :, None]).sum(axis=(1, 2)))
    return np.asarray(total)


def select(client, body):
    response = client.post("/hybrid/dynamics/shadow", json=body)
    assert response.status_code == 200, response.text[:1200]
    result = response.json()
    network = result["network"]
    assert network["historical_blocks"] == HISTORY_DAYS, network["reasons"]
    assert result["hybrid_no_op"] is not None
    assert all(w["metrics"] is not None for w in result["staffing_no_op"])
    scored = network["assessment"]
    admissible = {p["plan_id"]: p for p in scored["plans"] if p["admissible"]}
    assert set(admissible) == set(PLANS)
    recipient_gains = [0.0]
    for uid in PLANS[1:]:
        gain = next(
            u["expected_gain_minutes"] for u in admissible[uid]["units"] if u["unit_id"] == uid
        )
        recipient_gains.append(gain)
    selection = PLANS.index(scored["selected_plan_id"])
    return (
        selection,
        int(np.argmax(recipient_gains)),
        admissible[PLANS[selection]]["expected_gain_minutes"],
    )


def evaluate():
    rows = []
    with TestClient(app) as client:
        for s in SITES:
            roster = np.array([[2 + s % 2, 1], [1 + s % 3, 2], [2, 1 + s % 2]])
            history = records(s, roster)
            # Sensitivity: change only the prior attendance reports. No absent mobile can confer
            # a capacity benefit to any plan; no-op is the specified incumbent on a tie.
            absent_history = [
                {**r, "value": 0} if r["target"] == "reinforcement" else r for r in history
            ]
            assert select(client, payload(s, TEST, absent_history, roster)) == (0, 0, 0.0)
            rng = np.random.default_rng(49000 + s)
            for d in range(TEST_DAYS):
                at = TEST + d * DAY
                selected, recipient, expected_gain = select(client, payload(s, at, history, roster))
                demand, present = draw_shift(rng, s, roster)
                cost = observed_costs(demand, roster, present)
                total = cost.sum(axis=1)
                rows.append(
                    {
                        "site": s,
                        "day": d,
                        "present": present,
                        "selected": PLANS[selected],
                        "recipient": PLANS[recipient],
                        "expected_gain": expected_gain,
                        "gain": float(total[0] - total[selected]),
                        "gain_vs_recipient": float(total[recipient] - total[selected]),
                        "actual_minutes": float(total[selected]),
                        "no_op_minutes": float(total[0]),
                        "recipient_gain": float(total[0] - total[recipient]),
                        "donor_harm": float(cost[selected, 0] - cost[0, 0]),
                        "regret": float(total[selected] - total.min()),
                        "keep_regret": float(total[0] - total.min()),
                        "recipient_regret": float(total[recipient] - total.min()),
                    }
                )
    return rows


def summarize(rows):
    fields = (
        "expected_gain",
        "gain",
        "gain_vs_recipient",
        "actual_minutes",
        "no_op_minutes",
        "recipient_gain",
        "donor_harm",
        "regret",
        "keep_regret",
        "recipient_regret",
    )

    def mean(rs, k):
        return round(float(np.mean([r[k] for r in rs])), 5)

    return {
        "design": {
            "endpoint": "POST /hybrid/dynamics/shadow",
            "sites": len(SITES),
            "plans": list(PLANS),
            "units": list(UNITS),
            "hours": HOURS,
            "train_from": TRAIN.isoformat(),
            "history_days_per_site": HISTORY_DAYS,
            "holdout_from": TEST.isoformat(),
            "holdout_days_per_site": TEST_DAYS,
            "independence": (
                "Six independently simulated hospitals; each hospital repeats one allocation "
                "decision across eight new shifts with fixed history and equivalent public origins."
            ),
            "units_of_measure": "uncovered IDE and AS person-minutes",
            "regret_comparator": "best of three actions after observing that shift",
            "physical_scope": "empty beds at origin, synchronized load and attendance; zero travel",
            "interval": "Exploratory 95% paired site bootstrap (six synthetic sites).",
            "seed_train": "83000+site",
            "seed_test": "49000+site",
        },
        "decisions": len(rows),
        "all_absent_history_checks": len(SITES),
        "observed_mean": {k: mean(rows, k) for k in fields},
        "gain_intervals": {
            k: average([np.mean([r[k] for r in rows if r["site"] == s]) for s in SITES])
            for k in ("gain", "gain_vs_recipient")
        },
        "by_attendance": {
            str(present).lower(): {
                "n": len(group),
                "gain": mean(group, "gain"),
                "regret": mean(group, "regret"),
            }
            for present in (False, True)
            if (group := [r for r in rows if r["present"] == present])
        },
        "by_site": [
            {
                "site": s,
                "policy": sorted({r["selected"] for r in group}),
                "recipient_policy": sorted({r["recipient"] for r in group}),
                "gain": mean(group, "gain"),
                "regret": mean(group, "regret"),
                "recipient_gain": mean(group, "recipient_gain"),
            }
            for s in SITES
            if (group := [r for r in rows if r["site"] == s])
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    body = json.dumps(summarize(evaluate()), indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.out:
        args.out.write_text(body)
    else:
        print(body, end="")


if __name__ == "__main__":
    main()
