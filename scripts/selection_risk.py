"""Calibrate a fixed, already ranked forecast on disjoint synthetic sites.

Conformal scores use one preassigned independent draw per decision. The
marginal score uses one randomly assigned decision per site. The simultaneous
score takes the maximum over the three decisions of the same site, separately
for total wait and paired gain. Neither promises conditional, post-screening
or out-of-distribution coverage. Exchangeability of calibration and evaluation
site scores is required. Never refit the ranking on this calibration panel.

Probability calibration uses all controls but gives equal weight to each site,
decision and alternative within a menu. The illustrative screen can only put a
plan forward for human review. It never changes the original flags or executes
an intervention.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import minimize  # type: ignore[import-untyped]
from scipy.special import expit  # type: ignore[import-untyped]

Array = NDArray[np.float64]
Row = dict[str, Any]
TICKS = (4, 9, 15)
N_SITES = 24
DRAWS = 32
RISKS = ("p_worse", "p_loss60", "p_gain", "p_success")
OUTCOMES = ("total", "gain")
VERSION = "selection-risk-v1"
MIN_SUCCESS = 0.65
MAX_LOSS = 0.20
LOSS_MINUTES = 60.0
RIDGE = 0.01


def anchor(site: int) -> int:
    """Assign the decision independently of predictors and outcomes."""
    if type(site) is not int or site < 0:
        raise ValueError("Require a nonnegative integer site")
    return int(np.random.default_rng([513, site, 1]).choice(TICKS))


def _array(value: object, shape: tuple[int, ...]) -> Array:
    raw = np.asarray(value)
    if raw.dtype.kind not in "iuf" or raw.shape != shape or not np.isfinite(raw).all():
        raise ValueError("Require finite numeric values with the expected dimensions")
    return np.asarray(raw, dtype=float)


def _check(f: Row) -> int:
    required = ("plans", "unit_ids", "choice", "flagged", "predicted_by_unit", *RISKS)
    if any(k not in f for k in required):
        raise ValueError("Incomplete fixed forecast")
    names, units = f["plans"], f["unit_ids"]
    for ids in (names, units):
        if (
            not isinstance(ids, (list, tuple))
            or not all(isinstance(v, str) and v for v in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError("Require unique identifiers")
    n = len(names)
    if n < 2 or names[0] != "no_op" or len(units) != 3 or f["choice"] not in names:
        raise ValueError("Require maintenance first, an alternative and three units")
    flags = np.asarray(f["flagged"])
    if flags.shape != (n,) or flags.dtype.kind != "b" or flags[0]:
        raise ValueError("Require the original boolean alerts and an unflagged fallback")
    predicted = _array(f["predicted_by_unit"], (n, 3))
    j = int(names.index(f["choice"]))
    if (predicted < 0).any() or j != int(np.argmin(predicted.sum(1))):
        raise ValueError("Require a fixed minimum-expected-wait ranking")
    for k in RISKS:
        p = _array(f[k], (n, 3) if k == "p_worse" else (n,))
        if (p < 0).any() or (p > 1).any() or np.any(p[0] != 0):
            raise ValueError("Invalid probabilities or nonzero maintenance risk")
    for k in OUTCOMES:
        lo = _array(f.get(k + "_p10"), (n,))
        hi = _array(f.get(k + "_p90"), (n,))
        if (
            (lo > hi).any()
            or (k == "total" and (lo < 0).any())
            or (k == "gain" and (lo[0] != 0 or hi[0] != 0))
        ):
            raise ValueError("Invalid raw intervals")
    return j


def _logits(p: Array) -> Array:
    # A half draw avoids treating zero successes out of 32 as impossibility.
    q = np.clip(p, 0.5 / DRAWS, 1 - 0.5 / DRAWS)
    return np.asarray(np.log(q) - np.log1p(-q))


def _logistic(pairs: list[tuple[Array, Array]]) -> list[float]:
    x = _logits(np.concatenate([p.ravel() for p, _ in pairs]))
    y = np.concatenate([r.ravel() for _, r in pairs])
    w = np.concatenate([np.full(p.size, 1 / (len(pairs) * p.size)) for p, _ in pairs])

    def objective(ab: Array) -> tuple[float, Array]:
        a, b = ab
        z = a * x + b
        err = w * (expit(z) - y)
        loss = w @ (np.logaddexp(0, z) - y * z) + RIDGE * ((a - 1) ** 2 + b**2) / 2
        return float(loss), np.array([err @ x + RIDGE * (a - 1), err.sum() + RIDGE * b])

    opt = minimize(
        objective,
        [1.0, 0.0],
        jac=True,
        method="L-BFGS-B",
        bounds=[(0, None), (None, None)],
        options={"gtol": 1e-10, "ftol": 1e-14},
    )
    if not opt.success or not np.isfinite(opt.x).all():
        raise ValueError("Probability calibration did not converge")
    return [float(v) for v in opt.x]


def _transform(raw: Array, ab: object) -> Array:
    a, b = _array(ab, (2,))
    if a < 0:
        raise ValueError("Calibration slope must be nonnegative")
    result: Array = expit(a * _logits(raw) + b)
    result[0] = 0
    return result


def _cohere(p: dict[str, Array]) -> None:
    # For s = sum of the three marginal probabilities of increased wait,
    # the probability of any increase is at most u, and all three increase
    # with probability at least r. A total gain rules out all three worsening.
    # A local loss above 60 and a total gain together require some but not all
    # units to worsen, an event of probability at most u-r.
    worse = p["p_worse"]
    s = worse.sum(axis=1)
    u = np.minimum(1.0, s)
    r = np.maximum(0.0, s - (worse.shape[1] - 1))
    loss = p["p_loss60"] = np.minimum(p["p_loss60"], u)
    gain = p["p_gain"] = np.minimum(p["p_gain"], 1 - r)
    lower = np.maximum(0.0, gain - np.minimum(loss, u - r))
    upper = np.minimum(gain, 1 - loss)
    p["p_success"] = np.clip(p["p_success"], lower, upper)


def _bounds(f: Row, k: str, j: int) -> tuple[float, float, float]:
    lo, hi = float(f[k + "_p10"][j]), float(f[k + "_p90"][j])
    return lo, hi, max(hi - lo, 1.0)


def _rank(n: int) -> int:
    # Exact ceiling of 0.8*(n+1). No interpolation across sites.
    rank = (4 * (n + 1) + 4) // 5
    if rank > n:
        raise ValueError("Too few calibration sites for a finite 80% rank")
    return rank


def fit(rows: list[tuple[int, int, Row, Array]]) -> Row:
    """One horizon and frozen method per fit. Caller enforces disjoint site splits."""
    grouped: dict[int, dict[int, tuple[Row, Array]]] = {}
    for site, tick, f, y in rows:
        if type(site) is not int or site < 0 or type(tick) is not int or tick not in TICKS:
            raise ValueError("Unknown calibration site or decision")
        group = grouped.setdefault(site, {})
        if tick in group:
            raise ValueError("Duplicate site and decision")
        group[tick] = (f, y)
    if len(grouped) != N_SITES or any(set(group) != set(TICKS) for group in grouped.values()):
        raise ValueError("Require all three decisions for each of 24 calibration sites")
    rank = _rank(len(grouped))
    pairs: dict[str, list[tuple[Array, Array]]] = {k: [] for k in RISKS}
    scores: dict[str, list[float]] = {prefix + k: [] for k in OUTCOMES for prefix in ("", "joint_")}
    anchors = {}
    for site in sorted(grouped):
        target = anchor(site)
        anchors[str(site)] = target
        worst = dict.fromkeys(OUTCOMES, 0.0)
        for tick in TICKS:
            f, raw = grouped[site][tick]
            j = _check(f)
            y = _array(raw, (DRAWS, len(f["plans"]), 3))
            if (y < 0).any():
                raise ValueError("Wait must be nonnegative")
            total = y.sum(axis=2)
            gain = total[:, 0, None] - total
            local = y - y[:, 0:1]
            loss = local.max(axis=2) > LOSS_MINUTES
            events = {
                "p_worse": local > 0,
                "p_gain": gain > 0,
                "p_loss60": loss,
                "p_success": (gain > 0) & ~loss,
            }
            for k, values in events.items():
                pairs[k].append((np.asarray(f[k], dtype=float)[1:], values[:, 1:].mean(axis=0)))
            for k, value in (("total", total[0, j]), ("gain", gain[0, j])):
                lo, hi, width = _bounds(f, k, j)
                score = float(max(0.0, lo - value, value - hi) / width)
                if not np.isfinite(score):
                    raise ValueError("Nonfinite conformal score")
                worst[k] = max(worst[k], score)
                if tick == target:
                    scores[k].append(score)
        for k in OUTCOMES:
            scores["joint_" + k].append(worst[k])
    return {
        "method": VERSION,
        "coverage": 0.8,
        "sites": len(grouped),
        "rank": rank,
        "anchors": anchors,
        "draw_index": 0,
        "ridge": RIDGE,
        "loss_minutes": LOSS_MINUTES,
        "min_success": MIN_SUCCESS,
        "max_loss": MAX_LOSS,
        "maps": {k: _logistic(v) for k, v in pairs.items()},
        "expansion": {k: sorted(v)[rank - 1] for k, v in scores.items()},
    }


def apply(cal: Row, forecast: Row) -> Row:
    """Keep the pre-calibration ranking and mandatory review flags unchanged."""
    if (
        any(
            cal.get(k) != v
            for k, v in {
                "method": VERSION,
                "sites": N_SITES,
                "rank": _rank(N_SITES),
                "coverage": 0.8,
                "loss_minutes": LOSS_MINUTES,
                "min_success": MIN_SUCCESS,
                "max_loss": MAX_LOSS,
                "draw_index": 0,
                "ridge": RIDGE,
            }.items()
        )
        or not isinstance(cal.get("maps"), dict)
        or not isinstance(cal.get("expansion"), dict)
    ):
        raise ValueError("Incompatible calibration")
    j = _check(forecast)
    probs = {k: _transform(np.asarray(forecast[k], dtype=float), cal["maps"].get(k)) for k in RISKS}
    _cohere(probs)
    result: Row = {k: v.tolist() for k, v in probs.items()}
    for k in OUTCOMES:
        lo, hi, width = _bounds(forecast, k, j)
        previous = 0.0
        for prefix in ("", "joint_"):
            name = prefix + k
            amount = float(_array(cal["expansion"].get(name), ()))
            if amount < previous:
                raise ValueError("Invalid or non-nested conformal expansion")
            previous = amount
            left, right = lo - width * amount, hi + width * amount
            if not np.isfinite([left, right]).all():
                raise ValueError("Nonfinite calibrated interval")
            if k == "total":
                left = max(0.0, left)
            if k == "gain" and j == 0:
                left = right = 0.0
            result[name + "_interval"] = [left, right]
    reasons = []
    if not j:
        reasons.append("maintenance_first")
    else:
        if probs["p_success"][j] < MIN_SUCCESS:
            reasons.append("insufficient_success")
        if probs["p_loss60"][j] > MAX_LOSS:
            reasons.append("excess_local_risk")
    result.update(
        choice=forecast["choice"],
        abstain=bool(reasons),
        reasons=reasons,
        screen_choice="no_op" if reasons else forecast["choice"],
        selected_plan="no_op",
        recommendation_status="comparison_only",
        flagged=list(map(bool, forecast["flagged"])),
        requires_review=bool(forecast["flagged"][j] or not reasons),
    )
    return result
