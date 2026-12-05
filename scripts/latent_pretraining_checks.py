"""Development checks using the actual cockpit simulator and independent outcomes."""

from __future__ import annotations

from typing import Any

import numpy as np

from hospitalos.latent_world.departures import stay_forecasts
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    common_tape,
    simulate,
    validate_scenario_heads,
    wait_by_unit,
)
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import eight_hours
from scripts.latent_pretraining_data import DEV, request, truth

Labels = list[tuple[str | None, Candidate | None, Array, Array]]


def labels(long: ScenarioRequest, site: int) -> Labels:
    # One H8 truth per plan and draw. Slice it for H4 so the meter cannot
    # change early innovations when allocating horizon-sized random arrays.
    if long.horizon_hours != 8:
        raise ValueError("Generate the complete H8 outcome first")
    menu: list[tuple[str | None, Candidate | None]] = [(None, None), ("U0", None), ("U1", None)]
    menu.extend((None, p) for p in long.plans)
    result = []
    for priority, plan in menu:
        outcomes = [truth(long, site, 1000000 + site * 10 + j, priority, plan) for j in range(8)]
        actual = np.stack([o[0] for o in outcomes], axis=1)
        check_conservation(long, actual)
        result.append((priority, plan, actual, np.stack([o[1] for o in outcomes])))
    return result


def score(
    req: ScenarioRequest, site: int, net: GraphWorld, weights: dict[str, Any], menu: Labels
) -> dict[str, Any]:
    validate_scenario_heads(req, weights)
    tape = common_tape(req, weights)
    predicted = []
    observed = []
    errors = []
    brier = []
    coverage = []
    booked = np.array([s.id in {b.stay_id for b in req.departure_bookings} for s in req.stays])
    for priority, plan, full, hours in menu:
        allocation = tape.census.dispatch(req, (), priority)
        if allocation is None:
            raise ValueError("Missing shared dispatch")
        path = simulate(
            req,
            net,
            plan.moves if plan else (),
            weights,
            tape,
            plan.cleaning_priority if plan else None,
            allocation=allocation,
        )
        check_conservation(req, path)
        rows = stay_forecasts(
            req,
            np.asarray(weights["stay"]),
            weights["interval_margins"],
            draws=tape.census,
            allocation=allocation,
        )
        for row in rows:
            if row["id"] in allocation.exits:
                expected = np.mean(allocation.exits[row["id"]] < 60 * req.horizon_hours)
                if row["exit_within_horizon"] != expected:
                    raise ValueError("Individual and joint departures disagree")
        actual = full[: req.steps]
        prob = np.array([r["exit_within_horizon"] for r in rows])
        intervals = np.array([r["remaining_interval80_hours"] for r in rows])
        coverage.append(((hours >= intervals[:, 0]) & (hours <= intervals[:, 1])).mean(axis=0))
        brier.append(((prob - (hours < req.horizon_hours)) ** 2).mean(axis=0))
        errors.append(np.abs(path.mean(axis=1, keepdims=True) - actual).mean(axis=(0, 1, 2)))
        predicted.append(wait_by_unit(req, path).mean(axis=0))
        observed.append(wait_by_unit(req, actual).mean(axis=0))
    pred, obs = np.stack(predicted), np.stack(observed)
    effect = (pred - pred[0]) - (obs - obs[0])
    selected = int(pred.sum(axis=1).argmin())
    priority, plan, _, _ = menu[selected]
    return {
        "site": site,
        "plans": len(menu),
        "mae": np.mean(errors, axis=0).tolist(),
        "effect_mae_patient_min": float(np.abs(effect[1:]).mean()),
        "worst_local_effect_error_patient_min": float(np.abs(effect).max()),
        "estimated_regret_patient_min": float(obs[selected].sum() - obs.sum(axis=1).min()),
        "selected_plan": priority or (plan.id if plan else "maintain"),
        "exit_brier_booked": float(np.stack(brier)[:, booked].mean()),
        "exit_brier_other": float(np.stack(brier)[:, ~booked].mean()),
        "coverage80_booked": float(np.stack(coverage)[:, booked].mean()),
        "coverage80_other": float(np.stack(coverage)[:, ~booked].mean()),
    }


def evaluate(net: GraphWorld, weights: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "channels": [
            "queue",
            "occupied",
            "nursing_minutes",
            "arrivals",
            "admissions",
            "exits",
            "cleaning",
            "ready_beds",
        ],
        "oracle_futures": 8,
        "forecast_futures": 64,
    }
    modes = ("work_only", "action_state", "action_observed", "no_latent")
    groups: dict[str, list[dict[str, Any]]] = {}
    for site in DEV:
        short = request(site, False)
        long = eight_hours(short)
        outcomes = labels(long, site)
        for req in (short, long):
            for mode in modes:
                key = f"H{req.horizon_hours}/{mode}"
                scenario = ScenarioRequest.model_validate(
                    {**req.model_dump(), "flow_readout": mode}
                )
                groups.setdefault(key, []).append(score(scenario, site, net, weights, outcomes))
    for key, rows in groups.items():
        result[key] = {
            "sites": rows,
            "site_mean": {
                k: np.mean([row[k] for row in rows], axis=0).tolist()
                for k in rows[0]
                if k not in ("site", "selected_plan", "plans")
            },
        }
    return result
