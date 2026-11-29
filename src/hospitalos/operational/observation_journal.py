"""Immutable local synthetic forecasts and separately timed factual outcome receipts."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from math import fsum
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import Field, StrictInt, TypeAdapter, field_validator, model_validator

from hospitalos.decision_support.contracts import Skill
from hospitalos.decision_support.snapshot import load_profile, sha
from hospitalos.hybrid.planning import Candidate

from .contract import Closed, Identifier, Nonnegative, instant
from .dynamics_service import DynamicsRequest, DynamicsResult, EventQuery, WardBaseline
from .event_forecasts import EventDistribution, EventRecord, Target, visible_records
from .network_dynamics import StaffingPlan

HOUR = timedelta(hours=1)
Mode = Literal["prospective", "delayed_capture", "retrospective"]


class ClockRegression(ValueError):
    """A concurrent write was stamped later. A retry can use the current server clock."""


class FrozenForecast(Closed):
    query_id: str
    query: EventQuery
    window_start: datetime
    process_start: datetime | None
    distribution: EventDistribution


class CandidateAtOrigin(Closed):
    plan: StaffingPlan
    admissible: bool | None
    predicted_minutes: float | None
    predicted_unit_minutes: dict[str, float]
    hourly_uncovered_minutes: tuple[float, ...]


class FrozenEpisode(Closed):
    hospital_id: Identifier
    as_of: datetime
    horizon_end: datetime
    engine_fingerprint: str
    origin_fingerprint: str
    ledger_fingerprint: str
    inputs_fingerprint: str
    units: tuple[str, ...]
    selected_plan_id: str | None
    candidates: tuple[CandidateAtOrigin, ...]
    network_reasons: tuple[str, ...]
    hybrid_no_op: Candidate | None
    hybrid_reasons: tuple[str, ...]
    staffing_no_op: tuple[WardBaseline, ...]
    forecasts: tuple[FrozenForecast, ...]


class EpisodeSummary(Closed):
    episode_id: str
    hospital_id: str
    as_of: datetime
    recorded_at: datetime
    mode: Mode
    selected_plan_id: str | None
    receipt_count: int


class EventReceipt(Closed):
    kind: Literal["event"] = "event"
    query_id: Identifier
    source: Identifier
    sample: EventRecord


class WindowReceipt(Closed):
    hospital_id: Identifier
    source: Identifier
    start: datetime
    end: datetime
    available_at: datetime
    complete_window: Literal[True]
    revision: Annotated[StrictInt, Field(ge=1)] = 1
    withdrawn: bool = False

    @field_validator("start", "end", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def window(self) -> Self:
        if not self.start < self.end <= self.available_at:
            raise ValueError("A full-window receipt is available only after its end")
        return self


class ExecutionReceipt(WindowReceipt):
    """Attested staffing allocation across the completed horizon, including deviations."""

    kind: Literal["execution"] = "execution"
    plan: StaffingPlan | None = None

    @model_validator(mode="after")
    def has_actual(self) -> Self:
        if self.withdrawn != (self.plan is None):
            raise ValueError("An effective execution receipt must identify the actual plan")
        return self


class DeficitReceipt(WindowReceipt):
    kind: Literal["deficit"] = "deficit"
    unit_id: Identifier
    uncovered_minutes: dict[Skill, Nonnegative] | None = None

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.withdrawn != (self.uncovered_minutes is None) or (
            self.uncovered_minutes is not None and set(self.uncovered_minutes) != {"IDE", "AS"}
        ):
            raise ValueError("Attest both IDE and AS totals, or explicitly withdraw the reading")
        return self


Receipt = Annotated[EventReceipt | ExecutionReceipt | DeficitReceipt, Field(discriminator="kind")]
RECEIPT: TypeAdapter[Receipt] = TypeAdapter(Receipt)


class StampedReceipt(Closed):
    received_at: datetime
    receipt: Receipt


class ForecastScore(Closed):
    basis: Literal["observed_marginal_event"] = "observed_marginal_event"
    executed_plan_id: str | None = None
    query_id: str
    target: Target
    unit_id: str
    status: str
    predicted_mean: float | None = None
    observed_value: float | None = None
    absolute_error: float | None = None
    brier_score: float | None = None


class NetworkScore(Closed):
    window_start: datetime
    window_end: datetime
    basis: Literal["full_forecast_window", "post_freeze_full_hours"]
    status: str
    executed_plan_id: str | None = None
    predicted_minutes: float | None = None
    observed_minutes: float | None = None
    absolute_error: float | None = None


class EpisodeView(Closed):
    summary: EpisodeSummary
    episode: FrozenEpisode
    receipts: tuple[StampedReceipt, ...]
    forecasts: tuple[ForecastScore, ...]
    network: NetworkScore


@lru_cache(maxsize=1)
def _engine_id() -> str:
    # Binds the installed local source and native configuration actually used by these engines.
    package = Path(__file__).resolve().parents[1]
    digest = sha256()
    for name in ("hybrid", "decision_support", "operational"):
        for path in sorted((package / name).glob("*.py")):
            digest.update(path.relative_to(package).as_posix().encode() + b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _json(model: Closed) -> str:
    return json.dumps(
        model.model_dump(mode="json", exclude_computed_fields=True),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _plan_key(plan: StaffingPlan) -> tuple[str, tuple[str, ...]]:
    return plan.plan_id, tuple(sorted(_json(move) for move in plan.moves))


def _inputs(req: DynamicsRequest) -> str:
    # Hash only evidence visible to these native models. Raw simulator realizations and
    # patient-level input files are never retained in the journal.
    units = {w.unit_id for w in req.wards}
    labels = visible_records(
        (r for r in req.history if r.hospital_id == req.hybrid.hospital_id and r.unit_id in units),
        as_of=req.hybrid.at,
    )
    digest = sha256()
    for row in labels:
        digest.update(sha256(_json(row).encode()).digest())
    return sha(
        [
            req.hybrid.model_dump(mode="json", exclude={"events"}),
            req.min_samples,
            req.staffing.model_dump(mode="json") if req.staffing else None,
            *([req.placement.model_dump(mode="json")] if req.placement else []),
            load_profile(),
            digest.hexdigest(),
        ]
    )


def _freeze(req: DynamicsRequest, result: DynamicsResult) -> FrozenEpisode:
    origin = req.hybrid.at
    if result.ledger.as_of != origin or result.ledger.hospital_id != req.hybrid.hospital_id:
        raise ValueError("Request and server-produced forecast belong to different origins")
    by_effect = {row.effect_id: row for row in result.ledger.commitments}
    predictions: dict[str, FrozenForecast] = {}
    for answer in result.forecasts:
        q = answer.query
        qid = sha(
            [q.target, q.unit_id, q.context, q.effect_id, instant(q.at or origin).isoformat()]
        )
        row = by_effect[q.effect_id] if q.effect_id is not None else None
        process = (
            None
            if row is None
            else (row.requested_at if q.target == "transport" else row.started_at)
        )
        predictions[qid] = FrozenForecast(
            query_id=qid,
            query=q,
            window_start=instant(q.at or origin),
            process_start=process,
            distribution=answer.distribution,
        )
    assessed = result.network.assessment if result.network else None
    impacts = {item.plan_id: item for item in assessed.plans} if assessed else {}
    plans = (StaffingPlan(plan_id="no_op"), *(req.staffing.plans if req.staffing else ()))
    candidates = []
    for p in plans:
        impact = impacts.get(p.plan_id)
        candidates.append(
            CandidateAtOrigin(
                plan=p,
                hourly_uncovered_minutes=tuple(
                    fsum(vals)
                    for vals in zip(
                        *(u.hourly_uncovered_minutes for u in impact.units), strict=True
                    )
                )
                if impact
                else (),
                admissible=impact.admissible if impact else None,
                predicted_minutes=impact.expected_uncovered_minutes if impact else None,
                predicted_unit_minutes={
                    u.unit_id: u.expected_uncovered_minutes for u in impact.units
                }
                if impact
                else {},
            )
        )
    return FrozenEpisode(
        hospital_id=req.hybrid.hospital_id,
        as_of=origin,
        horizon_end=origin + timedelta(minutes=req.hybrid.horizon_minutes),
        engine_fingerprint=_engine_id(),
        origin_fingerprint=result.origin_fingerprint,
        ledger_fingerprint=result.ledger.fingerprint,
        inputs_fingerprint=_inputs(req),
        units=tuple(sorted(w.unit_id for w in req.wards)),
        selected_plan_id=assessed.selected_plan_id if assessed else None,
        candidates=tuple(sorted(candidates, key=lambda x: x.plan.plan_id)),
        network_reasons=result.network.reasons if result.network else (),
        hybrid_no_op=result.hybrid_no_op,
        hybrid_reasons=result.hybrid_reasons,
        staffing_no_op=tuple(sorted(result.staffing_no_op, key=lambda x: x.unit_id)),
        forecasts=tuple(predictions[k] for k in sorted(predictions)),
    )


def _suffix(ep: FrozenEpisode, recorded: datetime) -> datetime:
    boundary = recorded.replace(minute=0, second=0, microsecond=0)
    if boundary < recorded:
        boundary += HOUR
    return min(ep.horizon_end, max(ep.as_of, boundary))


def _deficit_slot(unit: str, start: datetime) -> str:
    return "deficit:" + unit + ":" + instant(start).isoformat()


def _match(ep: FrozenEpisode, r: Receipt, recorded: datetime) -> tuple[str, int, datetime, str]:
    if isinstance(r, EventReceipt):
        f = next((f for f in ep.forecasts if f.query_id == r.query_id), None)
        sample = r.sample
        if (
            f is None
            or sample.hospital_id != ep.hospital_id
            or sample.unit_id != f.query.unit_id
            or sample.target != f.query.target
            or sample.context != f.query.context
            or (sample.context_available_at is not None and sample.context_available_at > ep.as_of)
        ):
            raise ValueError("Label and frozen forecast scope differ")
        if f.process_start is not None:
            if (
                sample.sample_id != f.query.effect_id
                or sample.start != f.process_start
                or sample.end < ep.as_of
                or (sample.observed and not sample.withdrawn and sample.end == ep.as_of)
            ):
                raise ValueError("Wrong ongoing process, actual start or follow-up")
        elif sample.start != f.window_start or sample.end != f.window_start + HOUR:
            raise ValueError("Wrong hourly exposure for this forecast")
        if f.query.target == "reinforcement" and f.query.context == "all":
            raise ValueError("A factual attendance forecast needs a named person/slot context")
        return (
            "event:" + r.query_id,
            sample.revision,
            sample.available_at,
            sha([r.source, sample.sample_id]),
        )
    if r.hospital_id != ep.hospital_id or r.end != ep.horizon_end:
        raise ValueError("Realized staffing must match the hospital and the full forecast window")
    if isinstance(r, DeficitReceipt):
        if r.unit_id not in ep.units:
            raise ValueError("Unobserved unit in this episode")
        if r.start not in {ep.as_of, _suffix(ep, recorded)}:
            raise ValueError("Deficit window must span the horizon or the full hours after capture")
        return _deficit_slot(r.unit_id, r.start), r.revision, r.available_at, r.source
    if r.start != ep.as_of:
        raise ValueError("Attest the staffing allocation for the full decision horizon")
    return "execution", r.revision, r.available_at, r.source


def _network(ep: FrozenEpisode, recorded: datetime, latest: dict[str, Receipt]) -> NetworkScore:
    start = _suffix(ep, recorded)
    retrospective = start == ep.horizon_end
    if retrospective:
        start = ep.as_of
    fields = NetworkScore(
        status="awaiting_execution",
        window_start=start,
        window_end=ep.horizon_end,
        basis="full_forecast_window" if start == ep.as_of else "post_freeze_full_hours",
    )
    actual = latest.get("execution")
    if not isinstance(actual, ExecutionReceipt) or actual.plan is None:
        return fields
    plan = actual.plan
    fields = fields.model_copy(update={"executed_plan_id": plan.plan_id})
    choice = next((c for c in ep.candidates if _plan_key(c.plan) == _plan_key(plan)), None)
    if choice is None:
        return fields.model_copy(update={"status": "unmatched_execution"})
    amounts: list[float] = []
    for u in ep.units:
        obs = latest.get(_deficit_slot(u, start))
        if not isinstance(obs, DeficitReceipt) or obs.uncovered_minutes is None:
            return fields.model_copy(update={"status": "awaiting_deficits"})
        amounts.extend(obs.uncovered_minutes.values())
    total = fsum(amounts)
    if retrospective or choice.predicted_minutes is None:
        return fields.model_copy(
            update={
                "observed_minutes": total,
                "status": "retrospective" if retrospective else "forecast_unavailable",
            }
        )
    offset = (start - ep.as_of) // HOUR
    pred = fsum(choice.hourly_uncovered_minutes[offset:]) if offset else choice.predicted_minutes
    return fields.model_copy(
        update={
            "status": "scored",
            "predicted_minutes": pred,
            "observed_minutes": total,
            "absolute_error": abs(total - pred),
        }
    )


def _forecast(
    f: FrozenForecast, ep: FrozenEpisode, recorded: datetime, latest: dict[str, Receipt]
) -> ForecastScore:
    dist = f.distribution
    score = ForecastScore(
        query_id=f.query_id,
        target=f.query.target,
        unit_id=f.query.unit_id,
        status="awaiting_receipt",
        predicted_mean=dist.mean,
    )
    observed = latest.get("event:" + f.query_id)
    if not isinstance(observed, EventReceipt):
        return score
    s = observed.sample
    if s.withdrawn or dist.status != "ok" or recorded > f.window_start:
        status = (
            "withdrawn"
            if s.withdrawn
            else "forecast_unavailable"
            if dist.status != "ok"
            else "retrospective"
        )
        return score.model_copy(update={"status": status})
    actual = latest.get("execution")
    if isinstance(actual, ExecutionReceipt) and actual.plan is not None:
        score = score.model_copy(update={"executed_plan_id": actual.plan.plan_id})
    # Fixed binary events are completion within 30 remaining minutes or a strict exceedance.
    cutoff = {"arrivals": 3.0, "downstream": 0.0, "reinforcement": 0.0, "workload": 120.0}.get(
        f.query.target, 30.0
    )
    mass = dist.cdf(cutoff)
    if f.process_start is not None:
        minutes = (s.end - ep.as_of).total_seconds() / 60
        y = minutes if s.observed else None
        event = float(minutes <= cutoff) if s.observed else (0.0 if minutes >= cutoff else None)
    else:
        y = s.value
        assert y is not None
        event = float(y > cutoff)
        mass = 1.0 - mass if mass is not None else None
    absolute = None if y is None or dist.mean is None else abs(y - dist.mean)
    brier = None if mass is None or event is None else (mass - event) ** 2
    return score.model_copy(
        update={
            "status": "scored" if absolute is not None or brier is not None else "censored",
            "observed_value": y,
            "absolute_error": absolute,
            "brier_score": brier,
        }
    )


class ObservationJournal:
    """Append-only, opt-in journal. The server clock determines visibility of each write."""

    def __init__(self, path: str | Path) -> None:
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS dynamics_journal_meta_v1 (
                key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dynamics_episodes_v1 (
                id TEXT PRIMARY KEY, body TEXT NOT NULL, frozen TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dynamics_observations_v1 (
                episode TEXT NOT NULL REFERENCES dynamics_episodes_v1(id),
                slot TEXT NOT NULL, version INTEGER NOT NULL, owner TEXT NOT NULL,
                body TEXT NOT NULL, received TEXT NOT NULL, PRIMARY KEY(episode,slot,version));
            CREATE INDEX IF NOT EXISTS dynamics_freeze_time ON dynamics_episodes_v1(frozen,id);
        """)

        with self._transaction(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO dynamics_journal_meta_v1 VALUES ('journal_id',?)",
                (uuid4().hex,),
            )
            self.journal_id: str = db.execute(
                "SELECT value FROM dynamics_journal_meta_v1 WHERE key='journal_id'"
            ).fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield self._db

    @staticmethod
    def _advance(db: sqlite3.Connection, stamp: str) -> None:
        previous = db.execute(
            "SELECT value FROM dynamics_journal_meta_v1 WHERE key='last_write'"
        ).fetchone()
        if previous and previous[0] > stamp:
            raise ClockRegression("Server write time moved backwards; retry with the current clock")
        db.execute(
            "INSERT OR REPLACE INTO dynamics_journal_meta_v1 VALUES('last_write',?)", (stamp,)
        )

    @staticmethod
    def _now(value: datetime) -> str:
        return instant(value).isoformat(timespec="microseconds")

    @staticmethod
    def _summary(eid: str, ep: FrozenEpisode, stamp: str, count: int) -> EpisodeSummary:
        recorded = datetime.fromisoformat(stamp)
        mode: Mode = (
            "prospective"
            if recorded <= ep.as_of
            else "delayed_capture"
            if recorded < ep.horizon_end
            else "retrospective"
        )
        return EpisodeSummary(
            episode_id=eid,
            hospital_id=ep.hospital_id,
            as_of=ep.as_of,
            recorded_at=recorded,
            mode=mode,
            selected_plan_id=ep.selected_plan_id,
            receipt_count=count,
        )

    def record(
        self, request: DynamicsRequest, result: DynamicsResult, now: datetime
    ) -> EpisodeSummary:
        ep = _freeze(request, result)
        stamp = self._now(now)
        if instant(now) < ep.as_of:
            raise ValueError("Cannot capture a future origin")
        body = _json(ep)
        eid = sha(["dynamics-observation-v1", body])
        with self._transaction(write=True) as db:
            if db.execute(
                "INSERT OR IGNORE INTO dynamics_episodes_v1 VALUES(?,?,?)", (eid, body, stamp)
            ).rowcount:
                self._advance(db, stamp)
            row = db.execute(
                "SELECT frozen FROM dynamics_episodes_v1 WHERE id=?", (eid,)
            ).fetchone()
            if row[0] > stamp:
                raise ClockRegression("Clock precedes the existing freeze")
            count = db.execute(
                "SELECT COUNT(*) FROM dynamics_observations_v1 WHERE episode=? AND received<=?",
                (eid, stamp),
            ).fetchone()[0]
            return self._summary(eid, ep, row[0], count)

    def list_episodes(self, as_of: datetime, limit: int = 50) -> tuple[EpisodeSummary, ...]:
        if not 1 <= limit <= 200:
            raise ValueError("Limit must be 1..200")
        at = self._now(as_of)
        with self._transaction() as db:
            rows = db.execute(
                """SELECT e.id,e.body,e.frozen,
                (SELECT COUNT(*) FROM dynamics_observations_v1 r
                WHERE r.episode=e.id AND r.received<=?)
                FROM dynamics_episodes_v1 e WHERE e.frozen<=?
                ORDER BY e.frozen DESC,e.id LIMIT ?""",
                (at, at, limit),
            )
            return tuple(
                self._summary(eid, FrozenEpisode.model_validate_json(body), stamp, count)
                for eid, body, stamp, count in rows
            )

    def observe(self, episode_id: str, receipt: Receipt, now: datetime) -> EpisodeView:
        stamp = self._now(now)
        with self._transaction(write=True) as db:
            row = db.execute(
                "SELECT body,frozen FROM dynamics_episodes_v1 WHERE id=?",
                (episode_id,),
            ).fetchone()
            if not row:
                raise KeyError("Unknown episode at receipt time")
            if row[1] > stamp:
                raise ClockRegression("Clock precedes the existing freeze")
            ep = FrozenEpisode.model_validate_json(row[0])
            slot, version, source_time, owner = _match(ep, receipt, datetime.fromisoformat(row[1]))
            if source_time > instant(now):
                raise ValueError("Source availability is in the future")
            body = _json(receipt)
            old = db.execute(
                "SELECT body,received FROM dynamics_observations_v1 "
                "WHERE episode=? AND slot=? AND version=?",
                (episode_id, slot, version),
            ).fetchone()
            if old:
                if old[0] != body:
                    raise ValueError("Conflicting outcome version")
                if old[1] > stamp:
                    raise ClockRegression("Server clock precedes the existing receipt")
            else:
                evidence = db.execute(
                    "SELECT owner,MAX(received) FROM dynamics_observations_v1 "
                    "WHERE episode=? AND slot=? GROUP BY owner",
                    (episode_id, slot),
                ).fetchone()
                if evidence and evidence[0] != owner:
                    raise ValueError("Outcome identity changed")
                self._advance(db, stamp)
                db.execute(
                    "INSERT INTO dynamics_observations_v1 VALUES(?,?,?,?,?,?)",
                    (episode_id, slot, version, owner, body, stamp),
                )
        return self.view(episode_id, now)

    def view(self, episode_id: str, as_of: datetime) -> EpisodeView:
        at = self._now(as_of)
        with self._transaction() as db:
            row = db.execute(
                "SELECT body,frozen FROM dynamics_episodes_v1 WHERE id=? AND frozen<=?",
                (episode_id, at),
            ).fetchone()
            if not row:
                raise KeyError("Unknown episode at this time")
            ep = FrozenEpisode.model_validate_json(row[0])
            rows = db.execute(
                "SELECT slot,body,received FROM dynamics_observations_v1 "
                "WHERE episode=? AND received<=? ORDER BY slot,version",
                (episode_id, at),
            )
            latest: dict[str, Receipt] = {}
            stamped = []
            for slot, body, received in rows:
                receipt = RECEIPT.validate_json(body)
                latest[slot] = receipt
                stamped.append(
                    StampedReceipt(receipt=receipt, received_at=datetime.fromisoformat(received))
                )
            summary = self._summary(episode_id, ep, row[1], len(stamped))
        return EpisodeView(
            summary=summary,
            episode=ep,
            receipts=tuple(stamped),
            forecasts=tuple(_forecast(f, ep, summary.recorded_at, latest) for f in ep.forecasts),
            network=_network(ep, summary.recorded_at, latest),
        )
