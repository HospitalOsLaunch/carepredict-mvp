"""Marginal residual intervals from predictions sealed before factual outcomes were available."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .contract import Origin

Array = NDArray[np.float64]


def pressure_context(origin: Origin) -> list[float]:
    wards = origin.wards
    frames = origin.history[-3:]
    beds = sum(w.beds for w in wards)
    expected = max(1.0, sum(w.arrivals_per_hour for w in wards) / 2)
    return [
        sum(r.waiting for f in frames for r in f.wards.values()) / (len(frames) * beds),
        sum(r.nursing_backlog_minutes for f in frames for r in f.wards.values())
        / (len(frames) * beds * 30),
        sum(r.arrivals for f in frames for r in f.wards.values()) / (len(frames) * expected),
    ]


def residual_history(db: sqlite3.Connection, origin: Origin, channel: str) -> list[Array]:
    at = origin.at.isoformat()
    # Each physical origin can contribute at most two receipts (H4 and H8).
    # Choose the 32 most recent origins, then fetch both parts even if widely separated.
    keys = db.execute(
        "SELECT family FROM factual_receipts WHERE hospital_id=? AND channel=? AND received_at<=? "
        "AND errors IS NOT NULL ORDER BY received_at DESC, family LIMIT 64",
        (origin.hospital_id, channel, at),
    )
    families = list(dict.fromkeys(key.partition(":")[0] for (key,) in keys))[:32]
    if not families:
        return []
    receipt_keys = [key for family in families for key in (family, f"{family}:8", f"{family}:16")]
    placeholders = ",".join("?" for _ in receipt_keys)
    rows = db.execute(
        f"SELECT family,errors FROM factual_receipts WHERE family IN ({placeholders}) "
        "AND hospital_id=? AND channel=? AND received_at<=? AND errors IS NOT NULL",
        (*receipt_keys, origin.hospital_id, channel, at),
    )
    parts: dict[str, list[tuple[int, Array, list[float] | None]]] = {f: [] for f in families}
    for key, raw in rows:
        case = json.loads(raw)
        if isinstance(case, dict):
            part = (int(case.get("first_lead", 0)), np.asarray(case["errors"]), case["context"])
        else:
            part = (0, np.asarray(case), None)
        parts[key.partition(":")[0]].append(part)
    cases = []
    for family in families:
        ordered = sorted(parts[family], key=lambda p: p[0] + len(p[1]))
        lead, errors, context = ordered[-1]
        if lead:
            # A legacy H8 extension stored only its tail. Keep any actually
            # observed prefix and leave other leads missing.
            combined = np.full((lead + len(errors), *errors.shape[1:]), np.nan)
            for start, values, _ in ordered:
                combined[start : start + len(values)] = values
            errors = combined
        cases.append((errors, context))
    contextual = [(e, ctx) for e, ctx in cases if ctx is not None]
    if len(contextual) >= 8:
        values = np.asarray([ctx for _, ctx in contextual])
        median = np.median(values, axis=0)
        spread = np.maximum(np.median(np.abs(values - median), axis=0), 0.05)
        distance = np.abs((values - np.asarray(pressure_context(origin))) / spread).sum(axis=1)
        return [contextual[i][0] for i in np.argsort(distance, kind="stable")]
    return [errors for errors, _ in cases]


def intervals(mean: Array, cold: Array, beds: Array, history: list[Array]) -> dict[str, Any]:
    """Errors are recorded in units of bed capacity, separately for each target and lead."""
    scale = beds[:, None] * np.array([1.0, 1.0, 30.0])
    width = np.broadcast_to(cold, mean.shape).copy()
    counts = []
    for i in range(len(mean)):
        eligible = [
            observed[i]
            for observed in history
            if i < len(observed) and np.isfinite(observed[i][0, 0])
        ]
        if len(eligible) >= 8:
            eligible = eligible[: max(8, (len(eligible) + 1) // 2)]
        counts.append(len(eligible))
        if eligible:
            pooled = np.concatenate(eligible)
            rank = min(len(pooled), int(np.ceil((len(pooled) + 1) * 0.90))) - 1
            empirical = np.partition(pooled, rank, axis=0)[rank] * scale
            # During cold start, local observations may widen but cannot shrink the initial band.
            width[i] = np.maximum(width[i], empirical) if len(eligible) < 8 else empirical
    lo = np.maximum(0.0, mean - width)
    hi = mean + width
    hi[:, :, 1] = np.minimum(hi[:, :, 1], beds)
    return {"lower90": lo.tolist(), "upper90": hi.tolist(), "calibration_origins_by_lead": counts}
