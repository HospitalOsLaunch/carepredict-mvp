"""Dated half-hour evidence for offline site adaptation.

A shift is anchored to one request and one executed plan. A gap blocks the
rest of that shift because the recurrent network needs every preceding
observation. A later shift has its own initial state and can proceed. Raw
synthetic aggregates and derived scores are stored separately. Receipt
timestamps are supplied by the replay, not assigned by a live server.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import torch

from hospitalos.latent_world.admission_residual import LIMIT
from hospitalos.latent_world.regime import (
    SCALES,
    Array,
    Estimate,
    Evidence,
    estimate,
    stamp,
    utc,
)
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import initial_state
from scripts.latent_regime import Models
from scripts.latent_residual_fit import (
    Batch,
    batch,
    check_dirty,
    executed_plan,
    initial_dirty,
    nll,
    prediction,
)

STEP = timedelta(minutes=30)
VERSION = "intrashift-prefix-v2"
Observation = tuple[int, Array, datetime, datetime]


@dataclass(frozen=True)
class StreamEstimate(Estimate):
    cadence: str
    intervals: int
    shifts: int
    received: int
    pending: int


def _starting_counts(req: ScenarioRequest, row: Array) -> Array:
    """Check even an isolated late row, before its predecessor is available."""
    if row.shape != (len(req.origin.wards), 8) or not np.isfinite(row).all() or np.any(row < 0):
        raise ValueError("Invalid half-hour observation")
    beds = np.asarray([w.beds for w in req.origin.wards])
    counts = row[:, [0, 1, 3, 4, 5, 6, 7]]
    q, occ, arrivals, admitted, exits, blocked, ready = counts.T
    previous = np.stack((q + admitted - arrivals, occ - admitted + exits), axis=1)
    if (
        not np.array_equal(counts, np.floor(counts))
        or np.any(previous < 0)
        or np.any(previous[:, 1] > beds)
        or np.any(admitted > occ)
        or np.any(occ + blocked + ready != beds)
    ):
        raise ValueError("Invalid patient or bed counts")
    return previous


def _scores(b: Batch, delta: torch.Tensor, i: int) -> tuple[float, ...]:
    # Always score one interval, including when a delayed report closes a gap
    # and several intervals become available together. Never subtract two
    # rounded cumulative log likelihoods to infer one interval's contribution.
    one = b._replace(offset=b.offset[:, i], trials=b.trials[:, i], admitted=b.admitted[:, i])
    baseline = nll(one, torch.zeros_like(one.offset)).double().sum()
    return tuple(
        float(baseline - nll(one, (scale * delta[:, i]).clamp(-LIMIT, LIMIT)).double().sum())
        for scale in SCALES
    )


class Stream:
    """One SQLite journal can serve multiple synthetic sites and frozen bundles."""

    def __init__(self, path: Path | str, models: Models):
        self.models = models
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS stream_shifts(
                id INTEGER PRIMARY KEY, version TEXT NOT NULL, bundle TEXT NOT NULL,
                site TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, packet TEXT NOT NULL,
                UNIQUE(version,bundle,site,start)
            );
            CREATE TABLE IF NOT EXISTS stream_rows(
                shift INTEGER NOT NULL REFERENCES stream_shifts(id), idx INTEGER NOT NULL,
                released TEXT NOT NULL, recorded TEXT NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY(shift,idx)
            );
            CREATE TABLE IF NOT EXISTS stream_revisions(
                shift INTEGER NOT NULL REFERENCES stream_shifts(id), idx INTEGER NOT NULL,
                released TEXT NOT NULL, recorded TEXT NOT NULL, payload BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stream_scores(
                shift INTEGER NOT NULL REFERENCES stream_shifts(id), cadence TEXT NOT NULL,
                start TEXT NOT NULL, end TEXT NOT NULL,
                released TEXT NOT NULL, recorded TEXT NOT NULL, source TEXT NOT NULL,
                trials INTEGER NOT NULL, graph TEXT NOT NULL, linear TEXT NOT NULL,
                PRIMARY KEY(shift,cadence,start)
            );
        """)

    def close(self) -> None:
        self.db.close()

    def _shift(self, req: ScenarioRequest, packet: str) -> int:
        start = stamp(req.origin.at)
        end = stamp(utc(req.origin.at) + req.steps * STEP)
        key = (VERSION, self.models.key, req.origin.hospital_id)
        match = self.db.execute(
            """SELECT id,start,end,packet FROM stream_shifts
               WHERE version=? AND bundle=? AND site=? AND start<? AND end>?""",
            (*key, end, start),
        ).fetchone()
        if match is not None:
            if match[1:] != (start, end, packet):
                raise ValueError("Conflicting request, executed plan or overlapping shift")
            return int(match[0])
        cursor = self.db.execute(
            "INSERT INTO stream_shifts(version,bundle,site,start,end,packet) VALUES (?,?,?,?,?,?)",
            (*key, start, end, packet),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def append(
        self,
        req: ScenarioRequest,
        executed: str,
        index: int,
        row: Array,
        released: datetime,
        recorded: datetime,
    ) -> bool:
        return bool(self.append_many(req, executed, [(index, row, released, recorded)]))

    def append_many(
        self,
        req: ScenarioRequest,
        executed: str,
        rows: Iterable[Observation],
        *,
        correct_pending: bool = False,
    ) -> int:
        """Atomically import any subset. A redelivery cannot backdate the first receipt."""
        start = utc(req.origin.at)
        if (
            start < self.models.bundle.available_at
            or req.origin.lag_minutes
            or not req.shared_resources
            or not req.bed_turnover
            or req.shift_plan
        ):
            raise ValueError("Require synchronized shared observations and available models")
        executed_plan(req, executed)
        packet = req.model_dump_json().encode() + executed.encode()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            shift = self._shift(req, hashlib.sha256(packet).hexdigest())
            added = 0
            for index, raw, released, recorded in rows:
                if (
                    type(index) is not int
                    or not 0 <= index < req.steps
                    or not start + (index + 1) * STEP <= utc(released) <= utc(recorded)
                ):
                    raise ValueError("Invalid interval index or chronology")
                row = np.asarray(raw, dtype="<f8")
                _starting_counts(req, row)
                item = (stamp(released), stamp(recorded), row.tobytes())
                existing = self.db.execute(
                    "SELECT released,recorded,payload FROM stream_rows WHERE shift=? AND idx=?",
                    (shift, index),
                ).fetchone()
                if existing is not None:
                    if existing[0] == item[0] and existing[1] <= item[1] and existing[2] == item[2]:
                        continue
                    scored = self.db.execute(
                        "SELECT count(*) FROM stream_scores WHERE shift=? AND cadence='interval'",
                        (shift,),
                    ).fetchone()[0]
                    if not correct_pending or index < scored or item[1] <= existing[1]:
                        raise ValueError("Conflicting observation or backdated receipt")
                    # Preserve the original receipt for historical pending counts.
                    # The replacement cannot contribute evidence before its own receipt.
                    self.db.execute(
                        "INSERT INTO stream_revisions VALUES (?,?,?,?,?)", (shift, index, *existing)
                    )
                    self.db.execute(
                        "UPDATE stream_rows SET released=?,recorded=?,payload=? "
                        "WHERE shift=? AND idx=?",
                        (*item, shift, index),
                    )
                    added += 1
                    continue
                self.db.execute("INSERT INTO stream_rows VALUES (?,?,?,?,?)", (shift, index, *item))
                added += 1
            if added:
                self._extend(shift, req, executed, packet)
            elif not self.db.execute(
                "SELECT 1 FROM stream_rows WHERE shift=?", (shift,)
            ).fetchone():
                raise ValueError("Empty shift")
            return added

    @torch.no_grad()
    def _extend(self, shift: int, req: ScenarioRequest, executed: str, packet: bytes) -> None:
        raw = self.db.execute(
            "SELECT idx,released,recorded,payload FROM stream_rows WHERE shift=? ORDER BY idx",
            (shift,),
        ).fetchall()
        observed = {i: np.frombuffer(v, dtype="<f8").reshape(-1, 8) for i, _, _, v in raw}
        prefix = 0
        for i, row in observed.items():
            if i == 0 or i - 1 in observed:
                prev = initial_state(req) if not i else observed[i - 1]
                check_dirty(initial_dirty(req) if not i else prev[:, 6], row[:, 5], row[:, 6])
                if not np.array_equal(_starting_counts(req, row), prev[:, :2]):
                    raise ValueError("Inconsistent adjacent patient stocks")
            if i == prefix:
                prefix += 1
        scored = int(
            self.db.execute(
                "SELECT count(*) FROM stream_scores WHERE shift=? AND cadence='interval'", (shift,)
            ).fetchone()[0]
        )
        if prefix == scored:
            return
        # Rebuild the recurrent state from the true prefix. Only newly exposed
        # terms enter the journal. A shift has at most 16 cells.
        path = np.stack([observed[i] for i in range(prefix)])
        bundle = self.models.bundle
        b = batch(
            req, path[None, None], bundle.base, bundle.weights, factual_plan=executed, prefix=True
        )
        graph = prediction(bundle.nets["graph-510"], b)
        linear = prediction(bundle.nets["linear"], b)
        digest = hashlib.sha256(packet)
        released = recorded = utc(req.origin.at)
        for i, release, receipt, payload in raw[:prefix]:
            digest.update(payload)
            released = max(released, datetime.fromisoformat(release))
            recorded = max(recorded, datetime.fromisoformat(receipt))
            if i < scored:
                continue
            start = utc(req.origin.at) + i * STEP
            item = Evidence(
                req.origin.hospital_id,
                self.models.key,
                start,
                start + STEP,
                released,
                recorded,
                digest.hexdigest(),
                int(b.trials[:, i].sum()),
                _scores(b, graph, i),
                _scores(b, linear, i),
            )
            self._store(shift, "interval", item)
        if prefix == req.steps:
            # Preserve the exact previous experiment's whole-shift reduction
            # order. The two cadences are alternatives, never pooled.
            whole = self.models.evidence(
                req, path, executed=executed, released=released, recorded=recorded
            )
            self._store(shift, "shift", whole)

    def _store(self, shift: int, cadence: str, e: Evidence) -> None:
        self.db.execute(
            "INSERT INTO stream_scores VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                shift,
                cadence,
                stamp(e.start),
                stamp(e.end),
                stamp(e.released),
                stamp(e.recorded),
                e.source,
                e.trials,
                json.dumps(e.graph),
                json.dumps(e.linear),
            ),
        )

    def _evidence(self, site: str, at: datetime, cadence: str) -> list[Evidence]:
        rows = self.db.execute(
            """SELECT e.start,e.end,e.released,e.recorded,e.source,e.trials,e.graph,e.linear
               FROM stream_scores e JOIN stream_shifts s ON e.shift=s.id
               WHERE s.version=? AND s.bundle=? AND s.site=? AND e.cadence=? AND e.recorded<=?
               ORDER BY e.start""",
            (VERSION, self.models.key, site, cadence, stamp(at)),
        )
        return [
            Evidence(
                site,
                self.models.key,
                datetime.fromisoformat(start),
                datetime.fromisoformat(end),
                datetime.fromisoformat(release),
                datetime.fromisoformat(receipt),
                source,
                trials,
                tuple(json.loads(graph)),
                tuple(json.loads(linear)),
            )
            for start, end, release, receipt, source, trials, graph, linear in rows
        ]

    def intervals(self, site: str, at: datetime) -> list[Evidence]:
        """Effective release and receipt include the entire required prefix."""
        return self._evidence(site, at, "interval")

    def completed(self, site: str, at: datetime) -> list[Evidence]:
        return self._evidence(site, at, "shift")

    def as_of(
        self, site: str, at: datetime, model: str = "graph", cadence: str = "interval"
    ) -> StreamEstimate:
        if cadence not in ("interval", "shift") or model not in ("graph", "linear"):
            raise ValueError("Unknown cadence or correction model")
        params = (VERSION, self.models.key, site, stamp(at))
        with self.db:
            self.db.execute("BEGIN")
            rows = self._evidence(site, at, cadence)
            received = self.db.execute(
                """SELECT count(*) FROM (
                       SELECT shift,idx,min(recorded) AS recorded FROM (
                           SELECT shift,idx,recorded FROM stream_rows
                           UNION ALL SELECT shift,idx,recorded FROM stream_revisions
                       ) GROUP BY shift,idx
                   ) r JOIN stream_shifts s ON r.shift=s.id
                   WHERE s.version=? AND s.bundle=? AND s.site=? AND r.recorded<=?""",
                params,
            ).fetchone()[0]
            usable, shifts = self.db.execute(
                """SELECT count(*),count(DISTINCT e.shift)
                   FROM stream_scores e JOIN stream_shifts s ON e.shift=s.id
                   WHERE s.version=? AND s.bundle=? AND s.site=? AND e.recorded<=?
                   AND e.cadence='interval'""",
                params,
            ).fetchone()
        state = estimate(rows, "graph" if model == "graph" else "linear", at)
        intervals = sum((e.end - e.start) // STEP for e in rows)
        return StreamEstimate(
            **asdict(state),
            cadence=cadence,
            intervals=intervals,
            shifts=shifts if cadence == "interval" else len(rows),
            received=received,
            pending=received - usable,
        )
