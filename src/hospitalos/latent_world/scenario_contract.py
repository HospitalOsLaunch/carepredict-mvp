"""Public, dated inputs to operational scenarios."""

from __future__ import annotations

from datetime import datetime
from math import ceil
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .contract import Move, Nonneg, Origin
from .model import STEPS

Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Index = Annotated[float, Field(strict=True, ge=-3, le=3, allow_inf_nan=False)]
Series = Annotated[tuple[Index, ...], Field(min_length=STEPS, max_length=STEPS)]


class Bulletin(Closed):
    """Eight half-hours ending at +30,...,+240 min; indexes centered on ordinary activity."""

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


class Candidate(Closed):
    id: Identifier
    moves: Annotated[tuple[Move, ...], Field(min_length=1, max_length=12)]
    reference_at: datetime | None = None

    @field_validator("reference_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    def moves_at(self, decision: datetime) -> tuple[Move, ...] | None:
        """Undated plans start relative to the decision. Dated proposals keep their appointments."""
        if self.reference_at is None or self.reference_at == decision:
            return self.moves
        if self.reference_at > decision:
            raise ValueError("Candidate reference follows the decision")
        elapsed = (decision - self.reference_at).total_seconds() / 60
        if any(m.start_min < elapsed for m in self.moves):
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
        intervals = STEPS + ceil(self.origin.lag_minutes / 30)
        # Exit uniforms for newly admitted cohorts have shape [time,time,sample,ward].
        if intervals * intervals * self.samples * len(ids) * 8 > 64 * 1024**2:
            raise ValueError("Scenario exceeds the 64 MiB per-request cohort tape budget")
        if set(self.context) != ids or set(self.thresholds) != ids:
            raise ValueError("Require context and thresholds for each ward")
        if any(x.issued_at > self.origin.at for x in self.context.values()):
            raise ValueError("Bulletin was unavailable at forecast origin")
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
            aligned = p.moves_at(self.origin.at)
            if aligned is not None:
                self.check_plan(aligned)
        return self

    def check_plan(self, moves: tuple[Move, ...]) -> None:
        commitments = self.origin.decision_commitments()
        combined = commitments + moves
        self.origin.check_moves(combined)
        for t in sorted({0.0, *(v for m in combined for v in (m.start_min, m.end_min) if v < 240)}):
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
