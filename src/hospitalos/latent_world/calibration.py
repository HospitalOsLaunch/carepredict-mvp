"""Marginal residual intervals from predictions sealed before factual outcomes were available."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float64]


def residual_history(db: sqlite3.Connection, site: str, channel: str, at: datetime) -> list[Array]:
    rows = db.execute(
        "SELECT errors FROM factual_receipts WHERE hospital_id=? AND channel=? AND received_at<=? "
        "AND errors IS NOT NULL ORDER BY received_at DESC, rowid DESC LIMIT 32",
        (site, channel, at.isoformat()),
    )
    return [np.asarray(json.loads(row[0])) for row in rows]


def intervals(mean: Array, cold: Array, beds: Array, history: list[Array]) -> dict[str, Any]:
    """Errors are recorded in units of bed capacity, separately for each target and lead."""
    scale = beds[:, None] * np.array([1., 1., 30.])
    width = np.broadcast_to(cold, mean.shape).copy()
    counts = []
    for i in range(len(mean)):
        eligible = [observed[i] for observed in history if i < len(observed)]
        counts.append(len(eligible))
        if eligible:
            pooled = np.concatenate(eligible)
            rank = min(len(pooled), int(np.ceil((len(pooled) + 1) * 0.90))) - 1
            empirical = np.partition(pooled, rank, axis=0)[rank] * scale
            # During cold start, local observations may widen but cannot shrink the initial band.
            width[i] = np.maximum(width[i], empirical) if len(eligible) < 8 else empirical
    lo = np.maximum(0., mean-width)
    hi = mean+width
    hi[:,:,1] = np.minimum(hi[:,:,1], beds)
    return {"lower90": lo.tolist(), "upper90": hi.tolist(), "calibration_origins_by_lead": counts}
