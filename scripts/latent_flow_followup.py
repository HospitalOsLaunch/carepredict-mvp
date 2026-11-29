"""New-site interval calibration and unseen low-demand control after the original holdout."""

from __future__ import annotations

from typing import Any

import numpy as np

from hospitalos.latent_world.contract import Origin
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, events, first_incident, simulate
from scripts.evaluate_latent_world import stats
from scripts.latent_flow_benchmark import make_requests, meter, quantile


def errors(weights: dict[str, Any], sites: range, at_admission: bool) -> np.ndarray:
    vals = []
    c = np.array(weights["stay"])
    for site in sites:
        rng = np.random.default_rng([23456, site, int(at_admission)])
        rows = []
        for _ in range(100):
            planned = bool(rng.random() < 0.45)
            complex_ = bool(rng.random() < 0.28)
            age = 0.0 if at_admission else float(rng.uniform(0.1, 72))
            scale = np.exp(c[0] + planned * c[1] + complex_ * c[2])
            k = np.exp(c[3])
            lo, hi = scale * ((age / scale) ** k - np.log1p(-np.array([0.1, 0.9]))) ** (1 / k) - age
            truth = float(quantile(planned, complex_, age, rng.random(1))[0])
            rows.append(max(lo - truth, truth - hi))
        vals.append(rows)
    return np.array(vals)


def calibrate(w: dict[str, Any]) -> dict[str, float]:
    margins = {}
    for name, kind in (("admission", True), ("current", False)):
        vals = np.sort(errors(w, range(63, 75), kind).ravel())
        margins[name] = max(0.0, float(vals[int(np.ceil(0.8 * (len(vals) + 1))) - 1]))
    return margins


def quiet(req: ScenarioRequest) -> ScenarioRequest:
    raw = req.origin.model_dump()
    stays = []
    for ward in raw["wards"]:
        uid = ward["id"]
        ward["arrivals_per_hour"] *= 0.20
        group = [s for s in req.stays if s.unit_id == uid][: max(1, ward["beds"] // 3)]
        stays.extend(group)
        for frame in raw["history"]:
            data = frame["wards"][uid]
            data.update(
                waiting=0.0, occupied=float(len(group)), arrivals=0.0, nursing_backlog_minutes=0.0
            )
    return ScenarioRequest.model_validate(
        {**req.model_dump(), "origin": Origin.model_validate(raw), "stays": stays}
    )


def followup(model: Any, w: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, kind in (("admission", True), ("current", False)):
        e = errors(w, range(235, 247), kind)
        m = w["interval_margins"][name]
        out[name] = {
            "n": int(e.size),
            "margin_hours": m,
            "raw_coverage": stats((e <= 0).mean(1).tolist()),
            "calibrated_coverage": stats((e <= m).mean(1).tolist()),
        }
    total = clear = false_alert = no_new = false_new = 0
    for site in range(220, 226):
        for j, initial in enumerate(make_requests(site, 8, 101)):
            req = quiet(initial)
            y, _ = meter(req, (), site * 59 + j)
            pred = simulate(req, model, (), w, common_tape(req, w))
            total += 1
            if not events(req, y).any():
                clear += 1
                false_alert += int((events(req, pred).mean(1) >= 0.5).any())
            _, none = first_incident(req, y[:, None])
            _, p_none = first_incident(req, pred)
            if none:
                no_new += 1
                false_new += int(1 - p_none >= 0.5)
    out["quiet"] = {
        "origins": total,
        "observed_no_tension": clear,
        "false_cell_alerts_in_quiet_shifts": false_alert,
        "observed_no_new_incident": no_new,
        "predicted_any_new_in_those_shifts": false_new,
    }
    from hospitalos.latent_world.contract import Move
    from hospitalos.latent_world.scenarios import cost, explore

    gains = []
    regrets = []
    keep = []
    changed = 0
    worse = 0
    multistep = 0
    for site in range(250, 256):
        gs = []
        rs = []
        ks = []
        for i, req in enumerate(make_requests(site, 8, 109)):
            automatic = req.model_copy(update={"generate_plans": True, "plans": ()})
            fx = explore(automatic, model, 0, w)
            losses = {}
            for plan in fx["plans"]:
                moves = tuple(Move.model_validate(m) for m in plan["moves"])
                y, _ = meter(automatic, moves, 8_990_000 + site * 41 + i)
                losses[plan["id"]] = float(cost(automatic, y[:, None])[0])
            chosen = fx["selected_plan"]
            opt = min(losses.values())
            gain = losses["no_op"] - losses[chosen]
            gs.append(gain)
            rs.append(losses[chosen] - opt)
            ks.append(losses["no_op"] - opt)
            changed += int(chosen != "no_op")
            worse += int(gain < 0)
            multistep += int(chosen == "auto-sequence")
        gains.append(float(np.mean(gs)))
        regrets.append(float(np.mean(rs)))
        keep.append(float(np.mean(ks)))
    out["automatic_plans"] = {
        "origins": 48,
        "sites": 6,
        "changed": changed,
        "worse": worse,
        "selected_two_stage": multistep,
        "gain_vs_keep": stats(gains),
        "regret_selected": stats(regrets),
        "regret_keep": stats(keep),
    }
    return out
