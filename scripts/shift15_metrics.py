"""Paired synthetic policy evaluation with whole sites as sampling units.

Wait changes are relative to maintenance. Positive changes harm a unit.
Gains include abstentions. Conditional safety and success use only actions.
The worst regime is selected anew for each policy in each bootstrap replicate.
"""

from __future__ import annotations

from itertools import product
from typing import Any

import numpy as np
from numpy.typing import NDArray

from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS

Row = dict[str, Any]
Array = NDArray[np.float64]
HORIZONS = ("H4", "H8")
REGIMES = ("stable", "neutral", "reversed")
POLICIES = ("nominal", "robust", "blind", "adaptive")
PAIRS = (("robust", "nominal"), ("adaptive", "robust"), ("adaptive", "blind"))
MIN_COVERAGE = 0.05
REPLICATES = 10_000
SEED = 1515


def _natural(x: object) -> bool:
    return isinstance(x, int | np.integer) and not isinstance(x, bool) and int(x) >= 0


def _panel(rows: list[Row]) -> Array:
    """Pack site × draw × horizon × regime × policy × (3 deltas, active, revised)."""
    if not rows or any(not _natural(r[k]) for r in rows for k in ("site", "draw")):
        raise ValueError("Require nonempty site and draw IDs")
    axes = (
        sorted({r["site"] for r in rows}),
        sorted({r["draw"] for r in rows}),
        HORIZONS,
        REGIMES,
        POLICIES,
    )
    keys = ("site", "draw", "horizon", "regime", "policy")
    indexed = {tuple(r[k] for k in keys): r for r in rows}
    shape = tuple(map(len, axes))
    if len(indexed) != len(rows) or len(rows) != np.prod(shape):
        raise ValueError("Duplicate or incomplete paired panel")
    panel = np.empty((len(rows), 5))
    for i, key in enumerate(product(*axes)):
        if key not in indexed:
            raise ValueError("Missing paired outcome")
        r = indexed[key]
        initial, final, t = r["initial"], r["final"], r["changed_at"]
        if (
            not _natural(initial)
            or not _natural(final)
            or (t is not None) != (initial != final)
            or (t is not None and (not _natural(t) or not 0 < t < 2 * int(r["horizon"][1:])))
        ):
            raise ValueError("Inconsistent plan or revision time")
        raw = r["delta"]
        delta = np.asarray(raw)
        if (
            delta.shape != (3,)
            or delta.dtype.kind not in "iuf"
            or any(isinstance(x, bool | np.bool_) for x in raw)
            or not np.isfinite(delta).all()
            or (not final and np.any(delta != 0))
        ):
            raise ValueError("Require three finite deltas, all zero for maintenance")
        panel[i, :3] = delta
        panel[i, 3:] = (final != 0, t is not None)
    return panel.reshape(*shape, 5)


def _measure(block: Array) -> Row:
    delta = block[..., :3]
    active = block[..., 3].astype(bool)
    changed = block[..., 4].astype(bool)
    severe = delta.max(axis=-1) > LOSS_MINUTES
    gain = -delta.sum(axis=-1)
    success = (gain > 0) & ~severe
    return {
        "n": active.size,
        "actions": int(active.sum()),
        "changes": int(changed.sum()),
        "coverage": float(active.mean()),
        "change_rate": float(changed.mean()),
        "gain": float(gain.mean()),
        "mean_delta": delta.mean(axis=(0, 1)).tolist(),
        "success_given_action": float(success[active].mean()) if active.any() else None,
        "severe_given_action": float(severe[active].mean()) if active.any() else None,
        "severe": float(severe.mean()),
    }


def _contrasts(site_gain: Array, weights: Array) -> Row:
    # First row is the point estimate. All remaining rows are paired resamples.
    means = np.concatenate(
        (
            site_gain.mean(axis=0, keepdims=True),
            (weights @ site_gain.reshape(len(site_gain), -1) / len(site_gain)).reshape(
                -1, len(REGIMES), len(POLICIES)
            ),
        )
    )
    means = np.concatenate((means, means.min(axis=1, keepdims=True)), axis=1)
    result = {}
    for a, b in PAIRS:
        diff = means[:, :, POLICIES.index(a)] - means[:, :, POLICIES.index(b)]
        low, high = np.quantile(diff[1:], [0.025, 0.975], axis=0)
        result[f"{a}_vs_{b}"] = {
            name: {"estimate": float(diff[0, j]), "low": float(low[j]), "high": float(high[j])}
            for j, name in enumerate((*REGIMES, "worst"))
        }
    return result


def _verdict(cells: list[Row], lower: float) -> dict[str, bool]:
    checks = {
        "gain": lower > 0,
        "success": all(
            c["actions"] > 0 and c["success_given_action"] >= MIN_SUCCESS for c in cells
        ),
        "severe": all(c["actions"] > 0 and c["severe_given_action"] <= MAX_LOSS for c in cells),
        "coverage": all(c["coverage"] >= MIN_COVERAGE for c in cells),
    }
    return {**checks, "passed": all(checks.values())}


def summary(rows: list[Row]) -> Row:
    """Score a complete balanced panel. Intervals are exploratory and unadjusted."""
    panel = _panel(rows)
    n, draws = panel.shape[:2]
    weights = (
        np.random.default_rng(SEED).multinomial(n, np.full(n, 1 / n), size=REPLICATES).astype(float)
    )
    horizons = {}
    for i, horizon in enumerate(HORIZONS):
        block = panel[:, :, i]
        regimes = {
            regime: {policy: _measure(block[:, :, j, k]) for k, policy in enumerate(POLICIES)}
            for j, regime in enumerate(REGIMES)
        }
        contrasts = _contrasts(-block[..., :3].sum(axis=-1).mean(axis=1), weights)
        verdicts = {
            a: _verdict([regimes[r][a] for r in REGIMES], contrasts[f"{a}_vs_{b}"]["worst"]["low"])
            for a, b in (("robust", "nominal"), ("adaptive", "robust"))
        }
        horizons[horizon] = {"regimes": regimes, "contrasts": contrasts, "verdicts": verdicts}
    return {
        "sites": n,
        "draws_per_site": draws,
        "bootstrap": {"replicates": REPLICATES, "seed": SEED, "unit": "site", "level": 0.95},
        "horizons": horizons,
    }
