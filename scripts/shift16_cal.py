"""Offline calibration of an already nominated decision at one review time.

Fit the successive reviews in chronological order on the calibration sites.
The caller rolls forward decisions made with the earlier frozen maps and
supplies one nomination per realized prefix, including rejected nominations.
The target compares that nomination with continuing existing commitments
without any later additions. It is not a guarantee for the resulting policy.

Use separate maps for first interventions and additions to an earlier plan.
Each hidden control regime yields a pair of monotone logistic maps. Sites
carry equal total weight within each fit. Fewer than six sites in any regime
means abstention in this stratum. This is an exploratory support heuristic.
No regime label or observed outcome enters application of the frozen maps.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import minimize  # type: ignore[import-untyped]
from scipy.special import expit  # type: ignore[import-untyped]

from scripts.shift16_world import CAL

Row = dict[str, Any]
Array = NDArray[np.float64]
REGIMES = ("stable", "neutral", "reversed")
MIN_SITES = 6
RIDGE = 0.01
EPS = 0.5 / 16
VERSION = "shift16-review-v1"


def _integer(x: object) -> int:
    if isinstance(x, bool) or not isinstance(x, int | np.integer) or x < 0:
        raise ValueError("Require a nonnegative integer")
    return int(x)


def _clock(end: int, tick: int) -> None:
    if _integer(end) not in (8, 16) or _integer(tick) >= end:
        raise ValueError("Invalid review clock")


def _stratum(prior: int, tick: int) -> str:
    if _integer(prior) > min(3, tick):
        raise ValueError("Inconsistent count of previous decisions")
    return "later" if prior else "first"


def _logits(success: float, loss: float) -> Array:
    if any(
        isinstance(p, bool) or not isinstance(p, int | float | np.integer | np.floating)
        for p in (success, loss)
    ):
        raise ValueError("Expected numeric probabilities")
    pair = np.array([success, loss], dtype=float)
    if (
        not np.isfinite(pair).all()
        or (pair < 0).any()
        or (pair > 1).any()
        or pair.sum() > 1 + 1e-12
    ):
        raise ValueError("Incompatible raw success and loss probabilities")
    # Half a draw keeps Monte Carlo zeros and ones revisable.
    q = np.clip(pair, EPS, 1 - EPS)
    return np.asarray(np.log(q) - np.log1p(-q))


def _logistic(x: Array, y: Array, weights: Array) -> list[float]:
    identity = np.array([1.0, 0.0])

    def objective(ab: Array) -> tuple[float, Array]:
        z = ab[0] * x + ab[1]
        err = weights * (expit(z) - y)
        offset = ab - identity
        loss = weights @ (np.logaddexp(0, z) - y * z) + RIDGE * (offset @ offset) / 2
        return float(loss), np.array([err @ x, err.sum()]) + RIDGE * offset

    opt = minimize(
        objective,
        identity,
        jac=True,
        method="L-BFGS-B",
        bounds=[(0, None), (None, None)],
        options={"gtol": 1e-10, "ftol": 1e-14},
    )

    # Near a flat minimum a line search may stop at machine precision.
    # Check the constrained first-order condition for this strictly convex fit.
    def stationary(ab: Array) -> bool:
        if not np.isfinite(ab).all() or ab[0] < 0:
            return False
        _, grad = objective(ab)
        projected = ab - grad
        projected[0] = max(0.0, projected[0])
        return bool(np.max(np.abs(projected - ab)) <= 1e-7)

    if not stationary(opt.x):
        opt = minimize(
            objective,
            identity,
            jac=True,
            method="SLSQP",
            bounds=[(0, None), (None, None)],
            options={"ftol": 1e-14, "maxiter": 300},
        )
    if not stationary(opt.x):
        raise ValueError("Review calibration did not converge")
    return [float(v) for v in opt.x]


def _maps(rows: list[Row]) -> list[list[float]]:
    counts = Counter(r["site"] for r in rows)
    weights = np.array([1 / (len(counts) * counts[r["site"]]) for r in rows])
    x = np.stack([_logits(r["success"], r["loss"]) for r in rows])
    y = np.array([[r["won"], r["harmed"]] for r in rows], dtype=float)
    return [_logistic(x[:, k], y[:, k], weights) for k in range(2)]


def fit(rows: list[Row], end: int, tick: int) -> Row:
    """Fit only this horizon and tick. Missing nominations never count as successes."""
    _clock(end, tick)
    grouped: dict[str, dict[str, list[Row]]] = {
        kind: {g: [] for g in REGIMES} for kind in ("first", "later")
    }
    seen = set()
    required = {
        "site",
        "draw",
        "regime",
        "end",
        "tick",
        "prior",
        "won",
        "harmed",
        "success",
        "loss",
    }
    for r in rows:
        if not required.issubset(r):
            raise ValueError("Incomplete calibration nomination")
        site, draw, regime = _integer(r["site"]), _integer(r["draw"]), r["regime"]
        if site not in CAL or regime not in REGIMES:
            raise ValueError("Unknown calibration site or regime")
        if _integer(r["end"]) != end or _integer(r["tick"]) != tick:
            raise ValueError("Mixed review clocks")
        key = site, draw, regime
        if key in seen:
            raise ValueError("Duplicate nomination")
        seen.add(key)
        if any(not isinstance(r[k], bool | np.bool_) for k in ("won", "harmed")) or (
            r["won"] and r["harmed"]
        ):
            raise ValueError("Expected mutually exclusive boolean outcomes")
        _logits(r["success"], r["loss"])
        grouped[_stratum(r["prior"], tick)][regime].append(r)
    strata = {}
    for kind, groups in grouped.items():
        sites = {g: len({r["site"] for r in data}) for g, data in groups.items()}
        ready = min(sites.values()) >= MIN_SITES
        maps = {}
        if ready:
            for g, data in groups.items():
                ordered = sorted(data, key=lambda r: (r["site"], r["draw"]))
                maps[g] = _maps(ordered)
        strata[kind] = {
            "sites": sites,
            "n": {g: len(data) for g, data in groups.items()},
            "ready": ready,
            "maps": maps,
        }
    return {"method": VERSION, "end": int(end), "tick": int(tick), "strata": strata}


def apply(model: Row, success: float, loss: float, prior: int = 0) -> tuple[float, float] | None:
    """Worst-regime pair. A coherence conflict reduces success, never predicted harm."""
    if model.get("method") != VERSION:
        raise ValueError("Wrong calibration method")
    _clock(model["end"], model["tick"])
    x = _logits(success, loss)
    group = model["strata"][_stratum(prior, model["tick"])]
    if group["ready"] is False:
        return None
    if group["ready"] is not True or any(
        not MIN_SITES <= _integer(group["sites"][g]) <= len(CAL) for g in REGIMES
    ):
        raise ValueError("Invalid calibration support")
    ab = np.asarray([group["maps"][g] for g in REGIMES], dtype=float)
    if ab.shape != (3, 2, 2) or not np.isfinite(ab).all() or (ab[:, :, 0] < 0).any():
        raise ValueError("Invalid monotone calibration coefficients")
    prob = expit(ab[:, :, 0] * x + ab[:, :, 1])
    harm = float(prob[:, 1].max())
    return min(float(prob[:, 0].min()), 1 - harm), harm
