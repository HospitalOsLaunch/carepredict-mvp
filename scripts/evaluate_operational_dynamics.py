"""Synthetic qualification. Run from the checkout with PYTHONPATH=src (see --help).

Predefined comparisons, without model selection: chronological scoring at six targets on
24 independent sites; cold-start coverage and local forward holdout reported separately.
Duration scores condition on not having completed after 45 minutes. The network policies
use shifts drawn before the origin; independent physical scoring integrates every future.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from hospitalos.operational.event_forecasts import EventForecastModel, EventRecord
from hospitalos.operational.network_dynamics import (
    CoverageCell,
    MobileRealization,
    MobileRoster,
    NetworkOrigin,
    NetworkScenario,
    Redeployment,
    StaffingPlan,
    UnitScope,
    assess_network,
)

TRAIN = tuple(range(2100, 2124))
TEST = tuple(range(3100, 3124))
START = datetime(2026, 1, 1, tzinfo=UTC)
FIT = datetime(2026, 1, 20, tzinfo=UTC)
TEST_START = datetime(2026, 2, 1, tzinfo=UTC)
TARGETS = ("arrivals", "workload", "downstream", "reinforcement", "transport", "cleaning")
DURATION = frozenset(("transport", "cleaning"))
# Events for Brier scoring: upper-tail scalar events, completion within 30min for durations.
CUTOFF = {"arrivals": 3, "workload": 120, "downstream": 0, "reinforcement": 0}
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
AGE, NEXT = 45, 30
N_RESAMPLES = 4000


def average(rows):
    """Macro mean and fixed-seed site-block percentile interval (same index draws throughout)."""
    values = np.asarray(rows, dtype=float)
    rng = np.random.default_rng(450029)
    resamples = rng.integers(0, len(values), (N_RESAMPLES, len(values)))
    low, high = np.percentile(values[resamples].mean(axis=1), [2.5, 97.5])
    return [round(float(x), 6) for x in (values.mean(), low, high)]


def check_ledger():
    """A requested opening and its physical effect have separate clocks."""
    from hospitalos.operational.commitments import CommitmentRevision, replay_commitments

    counts = {"cases": 0, "duplicate_or_order_mismatches": 0, "asof_mismatches": 0}
    expiry_errors, persistence_errors = [], []
    for site in TEST:
        at = TEST_START + (site % 5) * HOUR
        hospital = f"H{site}"
        common = {
            "hospital_id": hospital,
            "commitment_id": "opening",
            "effect_id": "beds",
            "source": "bed-board",
            "requested_at": at,
            "kind": "temporary_capacity",
            "unit_id": "W",
            "resource_id": "extension",
            "effective_from": at,
            "effective_until": at + 5 * HOUR,
            "requested": 2,
        }
        versions = [
            CommitmentRevision(
                **common,
                version=1,
                event_at=at,
                available_at=at,
                status="requested",
                confirmed=0,
                realized=0,
            ),
            CommitmentRevision(
                **common,
                version=2,
                event_at=at + 20 * MINUTE,
                available_at=at + 70 * MINUTE,
                status="completed",
                effect_state="active",
                confirmed=1,
                realized=1,
            ),
        ]
        for delta, actual in [(0, 0), (69, 0), (70, 1), (299, 1), (300, 0)]:
            origin = at + delta * MINUTE
            state = replay_commitments(versions, hospital_id=hospital, as_of=origin)
            replay = replay_commitments(
                [versions[1], *versions, versions[0]], hospital_id=hospital, as_of=origin
            )
            quantity = sum(
                r.realized
                for r in state.commitments
                if r.applies_at(origin) and r.effect_state == "active"
            )
            counts["cases"] += 1
            counts["asof_mismatches"] += int(quantity != actual)
            counts["duplicate_or_order_mismatches"] += int(state.fingerprint != replay.fingerprint)
        # Matched no-op forecasts: both worlds have one active bed at the same origin.
        # Only the contractual expiry differs; at H+4 it has elapsed in the first world.
        origin = at + 2 * HOUR
        for lifetime, expected in ((2, 0), (48, 1)):
            expiration = origin + lifetime * HOUR
            observations = [r.model_copy(update={"effective_until": expiration}) for r in versions]
            visible = replay_commitments(observations, hospital_id=hospital, as_of=origin)
            active = [r for r in visible.commitments if r.effect_state == "active"]
            now = sum(r.realized for r in active if r.applies_at(origin))
            assert now == 1
            ahead = sum(r.realized for r in active if r.applies_at(origin + 4 * HOUR))
            expiry_errors.append(abs(ahead - expected))
            persistence_errors.append(abs(now - expected))
    counts["no_op_expiry_forecasts"] = len(expiry_errors)
    counts["no_op_expiry_mae_beds"] = float(np.mean(expiry_errors))
    counts["stock_persistence_mae_beds"] = float(np.mean(persistence_errors))
    assert counts["no_op_expiry_mae_beds"] == 0
    assert counts["asof_mismatches"] == counts["duplicate_or_order_mismatches"] == 0
    return counts


def realizations(rng, site, hour):
    """Observable synthetic outcomes depend on the time of day and a site shift."""
    shift = (site % 7 - 3) * 0.025
    peak = {8: 0.14, 14: 0.74, 20: 0.45}[hour]
    p = peak + shift
    return {
        "arrivals": int(rng.poisson(1 + 6 * p)),
        "workload": int(52 + 130 * p + rng.integers(-24, 25)),
        "downstream": int(rng.random() < 1 - p),
        "reinforcement": int(rng.random() < 1 - 0.78 * p),
        "transport": int(rng.choice([30, 65, 130], p=[0.32, 0.68 * (1 - p), 0.68 * p])),
        "cleaning": int(rng.choice([20, 70, 150], p=[0.42, 0.58 * (1 - p), 0.58 * p])),
    }


def local_samples(site, train):
    rng = np.random.default_rng(87000 + site + (0 if train else 50000))
    base = START if train else TEST_START
    samples = []
    for day in range(8 if train else 3):
        for hour in (8, 14, 20):
            at = base + day * DAY + hour * HOUR
            # For counts, downstream capacity and workload one full hourly exposure per unit.
            samples.append((at, realizations(rng, site, hour), rng.random(2) < 0.22))
    return samples


def records_for(site, samples):
    rows = []
    reference = {t: [] for t in TARGETS}
    for ix, (at, outcomes, censor) in enumerate(samples):
        for target, value in outcomes.items():
            duration = target in DURATION
            censored = duration and bool(censor[int(target == "cleaning")]) and value > 90
            follow = min(90, value) if censored else value
            end = at + (follow * MINUTE if duration else HOUR)
            rows.append(
                EventRecord(
                    sample_id=f"{site}:{ix}:{target}",
                    hospital_id=f"H{site}",
                    unit_id="ward",
                    target=target,
                    start=at,
                    end=end,
                    available_at=end + 5 * MINUTE,
                    observed=not censored,
                    value=None if duration else value,
                )
            )
            reference[target].append((follow, not censored) if duration else value)
    return rows, reference


def km_cdf(durations, age):
    """Conditional cumulative probability before age+30 among known survivors at age."""
    risk = [row for row in durations if row[0] > age]
    survival = 1.0
    for time in sorted({x for x, event in risk if event and x <= age + NEXT}):
        n_event = sum(t == time and flag for t, flag in risk)
        n_risk = sum(t >= time for t, _ in risk)
        survival *= 1 - n_event / n_risk
    return 1 - survival


def scalar_scores(values, probabilities, actual):
    """Exact CRPS via integral of squared CDF error and MAE of a lower median, in raw units."""
    support = np.asarray(values, dtype=float)
    cumulative = np.cumsum(probabilities)
    median = support[np.searchsorted(cumulative, 0.5)]
    grid = np.union1d(support, [actual])
    # Error is constant on each interval between adjacent atoms/outcome, zero outside.
    pos = np.searchsorted(support, grid[:-1], side="right")
    cdf = np.r_[0.0, cumulative][pos]
    crps = np.sum(np.diff(grid) * (cdf - (grid[:-1] >= actual)) ** 2)
    return crps, abs(median - actual)


def check_forecasts():
    cold_rows = [r for s in TRAIN for r in records_for(s, local_samples(s, True))[0]]
    cold = EventForecastModel.fit(cold_rows, as_of=FIT, min_samples=3)
    summary = {}
    for t in TARGETS:
        summary[t] = {
            "site_values": [],
            "reliability": [],
            "eligible": 0,
            "scored": 0,
            "cold_available": 0,
        }
    for s in TEST:
        rows, ref = records_for(s, local_samples(s, True))
        # Add post-cutoff outcomes with extreme values: they have no place in this fit.
        late = rows[0].model_copy(update={"revision": 2, "value": 9999, "available_at": TEST_START})
        model = EventForecastModel.fit([*rows, late], as_of=FIT, min_samples=3)
        clean_model = EventForecastModel.fit(rows, as_of=FIT, min_samples=3)
        site_scores = {t: [] for t in TARGETS}
        raw = {t: [] for t in TARGETS if t not in DURATION}
        for at, values, _ in local_samples(s, False):
            for t in TARGETS:
                age = AGE if t in DURATION else 0
                if t in DURATION and values[t] <= age:
                    continue
                kw = {"hospital_id": f"H{s}", "as_of": at + age * MINUTE}
                kw.update({"started_at": at} if t in DURATION else {"at": at})
                d = model.predict(t, "ward", **kw)
                assert d == clean_model.predict(t, "ward", **kw), (
                    "post-cutoff data changed a forecast"
                )
                summary[t]["eligible"] += 1
                summary[t]["cold_available"] += int(cold.predict(t, "ward", **kw).status == "ok")
                if d.status != "ok":
                    continue
                bound = NEXT if t in DURATION else CUTOFF[t]
                mass = d.cdf(bound)
                if mass is None:
                    continue
                if t in DURATION:
                    p, actual = mass, values[t] <= age + NEXT
                    base, restart = km_cdf(ref[t], age), km_cdf(ref[t], 0)
                else:
                    p, actual = 1 - mass, values[t] > bound
                    base = np.mean(np.asarray(ref[t]) > bound)
                    restart = base
                    atoms, frequencies = np.unique(ref[t], return_counts=True)
                    raw[t].append(
                        [
                            *scalar_scores(d.values, d.probabilities, values[t]),
                            *scalar_scores(atoms, frequencies / frequencies.sum(), values[t]),
                        ]
                    )
                site_scores[t].append(
                    [(p - actual) ** 2, (base - actual) ** 2, (restart - actual) ** 2, p - actual]
                )
                summary[t]["scored"] += 1
                summary[t]["reliability"].append((p, actual))
        for t, selected in raw.items():
            if selected:
                summary[t].setdefault("raw_site_scores", []).append(np.mean(selected, axis=0))
        for t, values in site_scores.items():
            if values:
                summary[t]["site_values"].append(np.mean(values, axis=0))
    for metrics in summary.values():
        vals = np.array(metrics.pop("site_values"))
        raw_values = np.array(metrics.pop("raw_site_scores", []))
        if len(raw_values):
            metrics["crps_model"] = average(raw_values[:, 0])
            metrics["crps_pooled_train"] = average(raw_values[:, 2])
            metrics["crps_model_minus_pooled"] = average(raw_values[:, 0] - raw_values[:, 2])
            metrics["median_mae_model"] = average(raw_values[:, 1])
            metrics["median_mae_pooled_train"] = average(raw_values[:, 3])
            metrics["median_mae_model_minus_pooled"] = average(raw_values[:, 1] - raw_values[:, 3])
        paired = metrics.pop("reliability")
        reliability = []
        for lower, upper in ((0.0, 0.25), (0.25, 0.5), (0.5, 0.75), (0.75, 1.0)):
            grouped = [(p, y) for p, y in paired if lower <= p and (p < upper or upper == 1.0)]
            reliability.append(
                {
                    "bounds": [lower, upper],
                    "count": len(grouped),
                    "mean_forecast": float(np.mean([p for p, _ in grouped])) if grouped else None,
                    "event_rate": float(np.mean([y for _, y in grouped])) if grouped else None,
                }
            )
        metrics["reliability_bins"] = reliability
        if not len(vals):
            continue
        metrics.update(
            sites_with_scores=len(vals),
            mean_probability_minus_outcome_ci=average(vals[:, 3]),
            brier_model=float(vals[:, 0].mean()),
            brier_pooled_train=float(vals[:, 1].mean()),
            brier_model_minus_pooled_ci=average(vals[:, 0] - vals[:, 1]),
            brier_pooled_reset_clock=float(vals[:, 2].mean()),
        )
    return summary


def check_size_scaling(origin, futures, plans, outcome, factor):
    """Replicate patients, physical capacity, and the entire mobile team at fixed demand per bed."""

    def copies(models):
        return [
            x.model_copy(update={"resource_id": f"{x.resource_id}-{k}"})
            for x in models
            for k in range(factor)
        ]

    bigger = NetworkOrigin(
        as_of=origin.as_of,
        hours=origin.hours,
        units=[
            UnitScope(
                unit_id=u.unit_id,
                reference_beds=factor * u.reference_beds,
                minimum_staff={
                    k: tuple(factor * x for x in floor) for k, floor in u.minimum_staff.items()
                },
            )
            for u in origin.units
        ],
        mobiles=copies(origin.mobiles),
    )
    scenarios = [
        NetworkScenario(
            scenario_id=f.scenario_id,
            weight=f.weight,
            mobile_states=copies(f.mobile_states),
            cells=[
                c.model_copy(
                    update={
                        "base_minutes": factor * c.base_minutes,
                        "stationary_staff": factor * c.stationary_staff,
                    }
                )
                for c in f.cells
            ],
        )
        for f in futures
    ]
    options = [StaffingPlan(plan_id=p.plan_id, moves=copies(p.moves)) for p in plans]
    result = assess_network(bigger, scenarios, options)
    assert result.selected_plan_id == outcome.selected_plan_id
    for small, big in zip(outcome.plans, result.plans, strict=True):
        for u, v in zip(small.units, big.units, strict=True):
            np.testing.assert_allclose(
                v.expected_uncovered_minutes, factor * u.expected_uncovered_minutes
            )
            np.testing.assert_allclose(
                v.uncovered_minutes_per_origin_bed, u.uncovered_minutes_per_origin_bed
            )


def network_case(site, case):
    """A shared congestion shock affects both recipients, donor and mobile availability."""
    rng = np.random.default_rng(770000 + site * 10 + case)
    at = TEST_START + case * DAY + 8 * HOUR
    roster = np.array([2 + (site % 3), 1 + (site % 2), 3 + (site % 4)])
    beds = list(6 * roster + np.array([1, 3, 2]))
    shifts = rng.integers(-28, 29, size=(3, 2))
    # Six published profiles. Frequencies estimated from 30 finished preceding shifts only.
    deltas = np.array(
        [[15, 0, 5], [-8, 97, 6], [-9, 8, 101], [89, 32, 35], [48, 94, 80], [36, 67, 28]]
    )
    weights = rng.dirichlet(np.full(6, 0.9))
    counts = rng.multinomial(30, weights)
    forecast_w = (counts + 0.5) / (counts.sum() + 3.0)
    names = ("donor", "B", "C")
    origin = NetworkOrigin(
        as_of=at,
        hours=2,
        units=[
            UnitScope(unit_id=u, reference_beds=int(b), minimum_staff={"IDE": (0, 0)})
            for u, b in zip(names, beds, strict=True)
        ],
        mobiles=[
            MobileRoster(
                resource_id="m",
                skill="IDE",
                home_unit=names[0],
                eligible_units=list(names),
                start_hour=0,
                end_hour=2,
            )
        ],
    )
    futures, private_cost = [], []
    for k, delta in enumerate(deltas):
        minutes = np.maximum(0, 60 * roster[:, None] + delta[:, None] + shifts)
        arrivals = [bool(k != 5), bool(k != 5)]
        travel = int(k == 4)
        cells = [
            CoverageCell(
                unit_id=u,
                skill="IDE",
                hour=h,
                base_minutes=int(minutes[j, h]),
                stationary_staff=int(roster[j]),
            )
            for j, u in enumerate(names)
            for h in range(2)
        ]
        scen = NetworkScenario(
            scenario_id=f"w{k}",
            weight=float(forecast_w[k]),
            cells=cells,
            mobile_states=[
                MobileRealization(resource_id="m", present_hours=arrivals, travel_hours=travel)
            ],
        )
        futures.append(scen)
        # Independent scalar ground truth for two future hours, three unit losses, three plans.
        choices = []
        for destination in range(3):
            cost = np.zeros(3)
            for h in range(2):
                for j in range(3):
                    mobile = int(
                        arrivals[h] and j == destination and (destination == 0 or h >= travel)
                    )
                    cost[j] += max(0, int(minutes[j, h]) - 60 * (int(roster[j]) + mobile))
            choices.append(cost)
        private_cost.append(choices)
    plans = [
        StaffingPlan(
            plan_id=u,
            moves=[
                Redeployment(
                    resource_id="m", from_unit="donor", to_unit=u, start_hour=0, end_hour=2
                )
            ],
        )
        for u in names[1:]
    ]
    policy = assess_network(origin, futures, plans)
    costs = np.array(private_cost)
    exact = np.einsum("w,wpu->pu", weights, costs)
    learn = np.einsum("w,wpu->pu", forecast_w, costs)
    for i, impact in enumerate(policy.plans):
        assert impact.admissible
        np.testing.assert_allclose(impact.expected_uncovered_minutes, learn[i].sum(), atol=1e-8)
        for row in impact.units:
            j = names.index(row.unit_id)
            np.testing.assert_allclose(row.expected_uncovered_minutes, learn[i, j], atol=1e-8)
            np.testing.assert_allclose(
                row.uncovered_minutes_per_origin_bed, learn[i, j] / beds[j], atol=1e-8
            )
    if case == 0:
        for scale in (2, 3):
            check_size_scaling(origin, futures, plans, policy, scale)
    j = ("no_op", "B", "C").index(policy.selected_plan_id)
    np.testing.assert_allclose(learn[j].sum(), learn.sum(axis=1).min(), atol=1e-8)
    local_gain = [0, learn[0, 1] - learn[1, 1], learn[0, 2] - learn[2, 2]]
    local = int(np.argmax(local_gain))
    total = exact.sum(axis=1)
    return np.array(
        [
            total[j] - total.min(),
            total[0] - total.min(),
            total[local] - total.min(),
            exact[j, 0] - exact[0, 0],
            exact[local, 0] - exact[0, 0],
            int(j != 0),
            int(local != 0),
        ]
    )


def check_network():
    rows = np.stack([np.mean([network_case(s, i) for i in range(6)], axis=0) for s in TEST])
    return {
        "sites": len(rows),
        "decisions": 6 * len(rows),
        "scale_invariance_cases": 2 * len(rows),
        "worlds_per_decision": 6,
        "regret_network": average(rows[:, 0]),
        "regret_keep": average(rows[:, 1]),
        "regret_recipient_only": average(rows[:, 2]),
        "delta_network_minus_keep": average(rows[:, 0] - rows[:, 1]),
        "delta_network_minus_recipient": average(rows[:, 0] - rows[:, 2]),
        "donor_extra_minutes_network": average(rows[:, 3]),
        "donor_extra_minutes_recipient": average(rows[:, 4]),
        "move_rate_network": average(rows[:, 5]),
        "move_rate_recipient": average(rows[:, 6]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = {
        "design": {
            "train_sites": [min(TRAIN), max(TRAIN)],
            "holdout_sites": [min(TEST), max(TEST)],
            "fit_as_of": FIT.isoformat(),
            "test_from": TEST_START.isoformat(),
            "local_history_days": 8,
            "heldout_days_forecast": 3,
            "bootstrap_sites": N_RESAMPLES,
            "units": {
                "brier": "squared probability",
                "crps_and_median_mae": "original target units per hour",
                "network_cost_regret": "uncovered care minutes",
            },
            "intervals": (
                "Lists of 3 numbers: equally weighted site mean, lower and upper "
                "95% percentile paired site-bootstrap bounds; unadjusted across targets."
            ),
            "calibration_bins": (
                "Episode-weighted diagnostics with left-inclusive probability bins "
                "and inclusive upper endpoint for the last bin."
            ),
            "scope": [
                "Ledger: one capacity effect at five origins and matched 2h/48h expiry at H+4.",
                "Events: strictly unseen hospitals abstain; scores after eight local history days.",
                "Network: synthetic profiles known a priori; frequencies learned on 30 shifts.",
                "Network oracle minimizes expected loss over three plans before realization.",
                "Tests of proportional replication are algebraic, not real size extrapolation.",
            ],
        },
        "state": check_ledger(),
        "events": check_forecasts(),
        "network": check_network(),
    }
    body = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.out:
        args.out.write_text(body)
    else:
        print(body, end="")


if __name__ == "__main__":
    main()
