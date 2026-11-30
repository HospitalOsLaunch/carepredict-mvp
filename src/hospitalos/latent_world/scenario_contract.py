"""Public, dated inputs to operational scenarios."""

from __future__ import annotations

from datetime import datetime
from math import ceil
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .contract import Minute, Move, Nonneg, Origin, Positive
from .model import STEPS

Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Index = Annotated[float, Field(strict=True, ge=-3, le=3, allow_inf_nan=False)]
Series = Annotated[tuple[Index, ...], Field(min_length=STEPS, max_length=16)]
Readout = Literal["full_state", "work_only", "no_latent", "action_state", "action_observed"]


class Bulletin(Closed):
    """One issued value per forecast half-hour, with zero denoting ordinary activity."""

    issued_at: datetime
    source: Identifier
    programmed_activity: Series
    weather_anomaly: Series
    gathering_activity: Series

    @field_validator("issued_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Stay(Closed):
    id: Identifier
    unit_id: Identifier
    admitted_at: datetime
    available_at: datetime
    planned: bool
    complex_discharge_at_admission: bool

    @field_validator("admitted_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Thresholds(Closed):
    minimum_nurses: Nonneg = 0.0
    queue_patients: Annotated[int, Field(strict=True, ge=1)]
    occupied_fraction: Annotated[float, Field(strict=True, gt=0, le=1)]
    outstanding_nursing_minutes: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
    max_added_wait_patient_minutes: Nonneg = 0.0
    max_wait_exceedance_probability: Probability = 0.0


class DirtyBed(Closed):
    bed_id: Identifier
    unit_id: Identifier
    dirty_since: datetime
    started_at: datetime | None = None
    expected_ready_at: datetime | None = None

    @field_validator("dirty_since", "started_at", "expected_ready_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None


class ConfirmedCleaningPriority(Closed):
    unit_id: Identifier
    start_at: datetime
    end_at: datetime
    available_at: datetime

    @field_validator("start_at", "end_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class BedTurnover(Closed):
    observed_at: datetime
    available_at: datetime
    teams: Annotated[int, Field(strict=True, ge=1, le=16)]
    service_minutes: dict[Identifier, Annotated[Positive, Field(ge=1, le=480)]]
    jobs: Annotated[tuple[DirtyBed, ...], Field(max_length=3000)]
    confirmed_priority: ConfirmedCleaningPriority | None = None

    @field_validator("observed_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.available_at < self.observed_at:
            raise ValueError("Cleaning data cannot be available before observation")
        if len({(j.unit_id, j.bed_id) for j in self.jobs}) != len(self.jobs):
            raise ValueError("Duplicate dirty bed")
        for j in self.jobs:
            if j.dirty_since > self.observed_at or (j.started_at is None) != (
                j.expected_ready_at is None
            ):
                raise ValueError("Require a known dirty bed and both start and ETA for active work")
            if (
                j.started_at is not None
                and j.expected_ready_at is not None
                and not (j.dirty_since <= j.started_at <= self.observed_at < j.expected_ready_at)
            ):
                raise ValueError("Active cleaning times inconsistent with the observation")
        if sum(j.started_at is not None for j in self.jobs) > self.teams:
            raise ValueError("More cleanings in progress than teams")
        p = self.confirmed_priority
        if p and (
            p.unit_id not in self.service_minutes
            or p.end_at <= p.start_at
            or p.available_at > self.available_at
        ):
            raise ValueError("Require a known, dated cleaning priority in the covered units")
        return self


class CleaningPriority(Closed):
    unit_id: Identifier
    start_min: Minute
    end_min: Minute

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_min <= self.start_min:
            raise ValueError("Cleaning priority requires a positive dispatch window")
        return self


class Candidate(Closed):
    id: Identifier
    moves: Annotated[tuple[Move, ...], Field(max_length=12)] = ()
    cleaning_priority: CleaningPriority | None = None
    reference_at: datetime | None = None

    @field_validator("reference_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    @model_validator(mode="after")
    def has_action(self) -> Self:
        if not self.moves and self.cleaning_priority is None:
            raise ValueError("A candidate requires a nursing loan or a cleaning priority")
        return self

    def cleaning_at(self, decision: datetime) -> CleaningPriority | None:
        p = self.cleaning_priority
        if p is None:
            return None
        elapsed = (decision - (self.reference_at or decision)).total_seconds() / 60
        if elapsed < 0:
            raise ValueError("Candidate reference follows the decision")
        if p.start_min < elapsed:
            return None
        return p.model_copy(
            update={"start_min": p.start_min - elapsed, "end_min": p.end_min - elapsed}
        )

    def moves_at(self, decision: datetime) -> tuple[Move, ...] | None:
        """Undated plans start relative to the decision. Dated proposals keep their appointments."""
        if self.reference_at is None or self.reference_at == decision:
            return self.moves
        if self.reference_at > decision:
            raise ValueError("Candidate reference follows the decision")
        elapsed = (decision - self.reference_at).total_seconds() / 60
        if any(m.start_min < elapsed for m in self.moves) or (
            self.cleaning_priority is not None and self.cleaning_priority.start_min < elapsed
        ):
            return None
        return tuple(
            m.model_copy(
                update={"start_min": m.start_min - elapsed, "end_min": m.end_min - elapsed}
            )
            for m in self.moves
        )


class ScenarioRequest(Closed):
    origin: Origin
    context: dict[Identifier, Bulletin]
    stays: Annotated[tuple[Stay, ...], Field(max_length=3000)]
    thresholds: dict[Identifier, Thresholds]
    plans: Annotated[tuple[Candidate, ...], Field(max_length=16)] = ()
    generate_plans: bool = True
    samples: Annotated[int, Field(strict=True, ge=8, le=256)] = 64
    seed: Annotated[int, Field(strict=True, ge=0, le=2147483647)] = 17
    alert_probability: Probability = 0.5
    horizon_hours: Literal[4, 8] = 4
    bed_turnover: BedTurnover | None = None
    flow_readout: Readout | None = None

    @property
    def steps(self) -> int:
        return 2 * self.horizon_hours

    @field_validator("origin")
    @classmethod
    def canonical_origin(cls, value: Origin) -> Origin:
        # Random tape columns follow stable ward identifiers across feed replays.
        return value.model_copy(
            update={
                "wards": tuple(sorted(value.wards, key=lambda w: w.id)),
                "edges": tuple(sorted(value.edges, key=lambda e: (e.source, e.target))),
                "commitments": tuple(sorted(value.commitments, key=lambda c: c.commitment_id)),
            }
        )

    @model_validator(mode="after")
    def ready(self) -> Self:
        from collections import Counter

        ids = {w.id for w in self.origin.wards}
        intervals = self.steps + ceil(self.origin.lag_minutes / 30)
        # Exit uniforms for newly admitted cohorts have shape [time,time,sample,ward].
        if intervals * intervals * self.samples * len(ids) * 8 > 64 * 1024**2:
            raise ValueError("Scenario exceeds the 64 MiB per-request cohort tape budget")
        if set(self.context) != ids or set(self.thresholds) != ids:
            raise ValueError("Require context and thresholds for each ward")
        if any(x.issued_at > self.origin.at for x in self.context.values()):
            raise ValueError("Bulletin was unavailable at forecast origin")
        if any(
            len(series) != self.steps
            for b in self.context.values()
            for series in (b.programmed_activity, b.weather_anomaly, b.gathering_activity)
        ):
            raise ValueError("Require an issued bulletin value for every forecast half-hour")
        if self.bed_turnover is not None:
            t = self.bed_turnover
            if (
                t.observed_at != self.origin.observed_at
                or t.available_at > self.origin.at
                or set(t.service_minutes) != ids
            ):
                raise ValueError(
                    "Cleaning census must match the last measurement and be known at decision"
                )
            dirty = Counter(j.unit_id for j in t.jobs)
            if set(dirty) - ids or any(
                dirty[w.id] + self.origin.history[-1].wards[w.id].occupied > w.beds
                for w in self.origin.wards
            ):
                raise ValueError("Dirty and occupied beds exceed the declared ward capacity")
        used = {s.id for s in self.stays}
        if len(used) != len(self.stays) or any(
            s.unit_id not in ids
            or s.admitted_at > self.origin.observed_at
            or not s.admitted_at <= s.available_at <= self.origin.at
            for s in self.stays
        ):
            raise ValueError("Stay identity or receipt time inconsistent with origin")
        counts = Counter(s.unit_id for s in self.stays)
        for u, r in self.origin.history[-1].wards.items():
            if counts[u] != r.occupied or not float(r.waiting).is_integer():
                raise ValueError("Simulation requires a complete integer initial census")
        if len({p.id for p in self.plans}) != len(self.plans) or any(
            p.id == "no_op" or p.id.startswith("auto-") for p in self.plans
        ):
            raise ValueError("Distinct plan identifiers required; no_op is implicit")
        for p in self.plans:
            priority = p.cleaning_at(self.origin.at)
            if p.cleaning_priority is not None and (
                self.bed_turnover is None or p.cleaning_priority.unit_id not in ids
            ):
                raise ValueError(
                    "Cleaning priority requires an observed cleaning census and known ward"
                )
            if priority is not None and priority.end_min > self.horizon_hours * 60:
                raise ValueError("Cleaning priority extends beyond the forecast")
            aligned = p.moves_at(self.origin.at)
            if aligned is not None:
                self.check_plan(aligned)
        return self

    def check_plan(self, moves: tuple[Move, ...]) -> None:
        if any(m.end_min > 60 * self.horizon_hours for m in moves):
            raise ValueError("Nursing loan extends beyond the forecast")
        commitments = self.origin.decision_commitments(60 * self.horizon_hours)
        combined = commitments + moves
        self.origin.check_moves(combined)
        for t in sorted(
            {
                0.0,
                *(
                    v
                    for m in combined
                    for v in (m.start_min, m.end_min)
                    if v < 60 * self.horizon_hours
                ),
            }
        ):
            for w in self.origin.wards:
                existing = w.nurses + sum(
                    (int(m.target == w.id) - int(m.source == w.id)) * m.fte
                    for m in commitments
                    if m.start_min <= t < m.end_min
                )
                delta = sum(
                    (int(m.target == w.id) - int(m.source == w.id)) * m.fte
                    for m in moves
                    if m.start_min <= t < m.end_min
                )
                if existing + delta + 1e-9 < min(existing, self.thresholds[w.id].minimum_nurses):
                    raise ValueError("Plan worsens a unit below its declared minimum staffing")
