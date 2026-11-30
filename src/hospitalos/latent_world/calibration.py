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
    rows = db.execute(
        "SELECT errors FROM factual_receipts WHERE hospital_id=? AND channel=? AND received_at<=? "
        "AND errors IS NOT NULL ORDER BY received_at DESC, rowid DESC LIMIT 32",
        (origin.hospital_id, channel, origin.at.isoformat()),
    )
    cases = [json.loads(row[0]) for row in rows]
    # Historical stores may contain the first, unconditional residual format.
    with_context = [c for c in cases if isinstance(c, dict)]
    if len(with_context) >= 8:
        values = np.asarray([c["context"] for c in with_context])
        median = np.median(values, axis=0)
        spread = np.maximum(np.median(np.abs(values - median), axis=0), 0.05)
        distance = np.abs((values - np.asarray(pressure_context(origin))) / spread).sum(axis=1)
        cases = [with_context[i] for i in np.argsort(distance, kind="stable")]
    residuals = []
    for case in cases:
        errors = np.asarray(case["errors"] if isinstance(case, dict) else case)
        lead = case.get("first_lead", 0) if isinstance(case, dict) else 0
        if lead:
            errors = np.concatenate((np.full((lead, *errors.shape[1:]), np.nan), errors))
        residuals.append(errors)
    return residuals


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
