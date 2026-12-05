"""As-of site adaptation for the offline admission residual experiment.

Each completed shift supplies log likelihood ratios against the physical
model. Replaying in event order handles late observations without rewriting
the information available at earlier decisions.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
from numpy.typing import NDArray

VERSION = "site-regime-v1"
SCALES = (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0)
PRIOR = (0.65,) + (0.35 / 6,) * 6
DAILY_RESET = 0.18
ACTIVE_THRESHOLD = 0.60
Model = Literal["graph", "linear"]
Array = NDArray[np.float64]


def utc(t: datetime) -> datetime:
    if t.utcoffset() is None:
        raise ValueError("Require an absolute observation or decision time")
    return t.astimezone(UTC)


def stamp(t: datetime) -> str:
    return utc(t).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Evidence:
    site: str
    bundle: str
    start: datetime
    end: datetime
    released: datetime
    recorded: datetime
    source: str
    trials: int
    graph: tuple[float, ...]
    linear: tuple[float, ...]

    def __post_init__(self) -> None:
        if not (
            self.site
            and self.bundle
            and self.source
            and isinstance(self.trials, int)
            and self.trials >= 0
            and utc(self.start) < utc(self.end) <= utc(self.released) <= utc(self.recorded)
        ):
            raise ValueError("Invalid site, source, exposure or chronology")
        for ratios in (self.graph, self.linear):
            if (
                len(ratios) != len(SCALES)
                or ratios[0] != 0
                or not all(math.isfinite(v) for v in ratios)
                or (not self.trials and any(ratios))
            ):
                raise ValueError("Invalid physical-relative log likelihoods")

    def scores(self, model: Model) -> tuple[float, ...]:
        if model == "graph":
            return self.graph
        if model == "linear":
            return self.linear
        raise ValueError("Unknown admission model")


class Ledger:
    """Append-only sufficient statistics. One factual outcome per non-overlapping shift."""

    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS admission_evidence(
           site TEXT NOT NULL, bundle TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
           released TEXT NOT NULL, recorded TEXT NOT NULL, source TEXT NOT NULL,
           trials INTEGER NOT NULL, graph TEXT NOT NULL, linear TEXT NOT NULL,
           PRIMARY KEY(site,bundle,start))""")

    def close(self) -> None:
        self.db.close()

    def append(self, e: Evidence) -> bool:
        row = (
            e.site,
            e.bundle,
            stamp(e.start),
            stamp(e.end),
            stamp(e.released),
            stamp(e.recorded),
            e.source,
            e.trials,
            json.dumps(e.graph),
            json.dumps(e.linear),
        )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                """SELECT site,bundle,start,end,released,recorded,source,trials,graph,linear
                FROM admission_evidence WHERE site=? AND bundle=? AND start<? AND end>?""",
                (e.site, e.bundle, row[3], row[2]),
            ).fetchone()
            if existing is not None:
                # Redelivery may be later. Never move first receipt backwards.
                if existing[:5] == row[:5] and existing[5] <= row[5] and existing[6:] == row[6:]:
                    return False
                raise ValueError("Conflicting or overlapping factual observation")
            self.db.execute("INSERT INTO admission_evidence VALUES (?,?,?,?,?,?,?,?,?,?)", row)
        return True

    def as_of(self, site: str, bundle: str, at: datetime) -> list[Evidence]:
        rows = self.db.execute(
            """SELECT start,end,released,recorded,source,trials,graph,linear
            FROM admission_evidence WHERE site=? AND bundle=? AND recorded<=? ORDER BY start""",
            (site, bundle, stamp(at)),
        )
        return [
            Evidence(
                site,
                bundle,
                datetime.fromisoformat(a),
                datetime.fromisoformat(b),
                datetime.fromisoformat(c),
                datetime.fromisoformat(d),
                source,
                n,
                tuple(json.loads(g)),
                tuple(json.loads(linear)),
            )
            for a, b, c, d, source, n, g, linear in rows
        ]


@dataclass(frozen=True)
class Estimate:
    scale: float
    reason: str
    probability_active: float
    posterior: tuple[float, ...]
    observations: int
    trials: int
    latest_end: str | None


def age(p: Array, elapsed: timedelta) -> Array:
    days = elapsed.total_seconds() / 86400
    if days < 0:
        raise ValueError("Cannot propagate backwards")
    keep = (1 - DAILY_RESET) ** days
    return np.asarray(keep * p + (1 - keep) * np.asarray(PRIOR))


def estimate(rows: list[Evidence], model: Model, at: datetime) -> Estimate:
    """Filter the latent scale. The physical model is an explicit discrete state."""
    p = np.asarray(PRIOR)
    previous = None
    trials = 0
    for e in rows:
        if (
            (e.site, e.bundle) != (rows[0].site, rows[0].bundle)
            or utc(e.recorded) > utc(at)
            or (previous is not None and utc(e.start) < previous)
        ):
            raise ValueError("Require one site and model with ordered available observations")
        if previous is not None:
            p = age(p, utc(e.end) - previous)
        scores = np.log(p.clip(min=1e-300)) + np.asarray(e.scores(model))
        p = np.exp(scores - scores.max())
        p /= p.sum()
        previous = utc(e.end)
        trials += e.trials
    before = 1 - float(p[0])
    if previous is not None:
        p = age(p, utc(at) - previous)
    active = 1 - float(p[0])
    scale = 0.0
    if not trials:
        reason = "no_evidence"
    elif active < ACTIVE_THRESHOLD:
        reason = "stale" if before >= ACTIVE_THRESHOLD else "insufficient_support"
    else:
        # Select a supported scale conditional on using a correction. Weight
        # ambiguity toward the smaller value by choosing the lower median.
        scale = SCALES[1 + int(np.searchsorted(np.cumsum(p[1:]), active / 2))]
        reason = "active"
    return Estimate(
        scale,
        reason,
        active,
        tuple(map(float, p)),
        len(rows),
        trials,
        stamp(previous) if previous else None,
    )


def rolling(rows: list[Evidence], model: Model) -> float:
    """MAIN-H4-10 comparator, last six available shifts, two-nat penalty."""
    if not rows:
        return 0.0
    score = np.sum([e.scores(model) for e in rows[-6:]], axis=0, dtype=float)
    score[1:] -= 2.0
    return SCALES[int(np.argmax(score))]


def frontier(names: list[str], costs: Array) -> list[str]:
    """Minimize total wait and the largest signed ward increase from maintenance.

    Keep ties. If maintenance itself is dominated it remains available as the
    separate fallback. Flags and realized outcomes do not enter this frontier.
    """
    if (
        not names
        or names[0] != "no_op"
        or costs.ndim != 2
        or len(costs) != len(names)
        or not np.isfinite(costs).all()
    ):
        raise ValueError("Require maintenance first and finite per-ward costs")
    objectives = np.stack((costs.sum(1), (costs - costs[0]).max(1)), axis=1)
    return [
        name
        for name, point in zip(names, objectives, strict=True)
        if not np.any(np.all(objectives <= point, axis=1) & np.any(objectives < point, axis=1))
    ]
