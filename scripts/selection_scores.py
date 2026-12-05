"""Evaluate frozen rankings, interval forecasts and review decisions on paired futures."""

from __future__ import annotations

from typing import Any

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.selection_risk import LOSS_MINUTES, RISKS

Row = dict[str, Any]


def events(y: Array) -> dict[str, Array]:
    delta = y - y[:, :1]
    gain = delta.sum(2) < 0
    loss = delta.max(2) > LOSS_MINUTES
    return {
        k: np.asarray(v, dtype=float)
        for k, v in {
            "p_worse": delta > 0,
            "p_gain": gain,
            "p_loss60": loss,
            "p_success": gain & ~loss,
        }.items()
    }


def controls_summary(y: Array) -> Row:
    total = y.sum(2)
    return {
        "by_unit": y.mean(0).tolist(),
        "best": int(total.mean(0).argmin()),
        "unstable_best": bool(total[:16].mean(0).argmin() != total[16:].mean(0).argmin()),
        **{k: v.mean(0).tolist() for k, v in events(y).items()},
    }


def interval_metrics(values: Array, lo: float, hi: float) -> dict[str, float]:
    if not np.isfinite([lo, hi]).all() or hi < lo:
        raise ValueError("Invalid forecast bounds")
    covered = (values >= lo) & (values <= hi)
    return {
        "coverage": float(covered.mean()),
        "width": float(hi - lo),
        "score": float(
            hi - lo + 10 * np.mean(np.maximum(lo - values, 0) + np.maximum(values - hi, 0))
        ),
        "first": float(covered[0]),
    }


def score(row: Row, y: Array, *, draws: int = 32) -> dict[str, float]:
    f, c = row["forecast"], row["calibrated"]
    names = f["plans"]
    if (
        draws <= 0
        or y.shape != (draws, len(names), 3)
        or not np.isfinite(y).all()
        or np.any(y < 0)
        or names[0] != "no_op"
        or c["choice"] != f["choice"]
        or c["flagged"] != f["flagged"]
        or c["selected_plan"] != "no_op"
        or c["screen_choice"] != ("no_op" if c["abstain"] else f["choice"])
    ):
        raise ValueError("Inconsistent predictions or decision contract")
    j = names.index(f["choice"])
    k = names.index(c["screen_choice"])
    total = y.sum(2)
    costs = total.mean(0)
    predicted = np.asarray(f["predicted_by_unit"])
    actual = y.mean(0)
    effect = actual - actual[0]
    outcomes = events(y)
    result = {
        "regret": float(costs[j] - costs.min()),
        "effect_mae": float(np.abs(predicted[1:] - predicted[0] - effect[1:]).mean()),
        "worst_unit": float(effect[j].max()),
        "gain": float(costs[0] - costs[j]),
        "review_flag": float(f["flagged"][j]),
        "maintenance_first": float(j == 0),
        "screened": float(not c["abstain"]),
        "screen_regret": float(costs[k] - costs.min()),
        "screen_gain": float(costs[0] - costs[k]),
        "screen_worst_unit": float(effect[k].max()),
        "top_success": float(outcomes["p_success"][:, j].mean()),
        "top_loss60": float(outcomes["p_loss60"][:, j].mean()),
        "top_forecast_success": float(c["p_success"][j]),
        "top_forecast_loss60": float(c["p_loss60"][j]),
    }
    for name, p in (("raw", f), ("cal", c)):
        for risk in RISKS:
            pred = np.asarray(p[risk])
            actual_event = outcomes[risk]
            result[f"{name}_brier_{risk}"] = float(np.mean((actual_event[:, 1:] - pred[1:]) ** 2))
            result[f"{name}_top_brier_{risk}"] = float(np.mean((actual_event[:, j] - pred[j]) ** 2))
    for field, values in (("total", total[:, j]), ("gain", total[:, 0] - total[:, j])):
        for tag, bounds in (
            ("raw", [f[field + "_p10"][j], f[field + "_p90"][j]]),
            ("cal", c[field + "_interval"]),
            ("joint", c["joint_" + field + "_interval"]),
        ):
            result.update(
                {f"{tag}_{field}_{key}": v for key, v in interval_metrics(values, *bounds).items()}
            )
    return result
