"""Calibrate assigned-bed placement times from dated, versioned observation receipts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from math import ceil, fsum
from typing import Annotated, Self

from pydantic import Field, StrictInt, field_validator, model_validator

from .contract import Closed, Identifier, instant
from .placement import PlacementDelay


class PlacementReceipt(Closed):
    hospital_id: Identifier
    unit_id: Identifier
    bed_id: Identifier
    # Stable episode identifier, unique within the hospital across bed/unit corrections.
    cycle_id: Identifier
    request_id: Identifier
    source: Identifier
    version: Annotated[StrictInt, Field(ge=1)] = 1
    bed_ready_at: datetime
    request_ready_at: datetime
    assigned_at: datetime
    observed_through: datetime
    installed_at: datetime | None = None
    available_at: datetime

    @field_validator(
        "bed_ready_at",
        "request_ready_at",
        "assigned_at",
        "observed_through",
        "installed_at",
        "available_at",
    )
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else instant(value)

    @property
    def start(self) -> datetime:
        return max(self.bed_ready_at, self.request_ready_at, self.assigned_at)

    @model_validator(mode="after")
    def chronology(self) -> Self:
        if self.observed_through < self.start or self.available_at < self.observed_through:
            raise ValueError("Placement prerequisites and observation must precede receipt")
        if (
            self.installed_at is not None
            and not self.start <= self.installed_at <= self.observed_through
        ):
            raise ValueError("Installed time outside the observed placement interval")
        return self


class PlacementFit(Closed):
    support: tuple[int, ...]
    weights: tuple[float, ...]
    cycles: int
    observed_installations: int
    horizon_minutes: int
    probability_still_waiting_at_horizon: float
    placement_restricted_mean_minutes: float
    raw_restricted_mean_minutes: float

    def as_delay(self) -> PlacementDelay:
        """Keep the follow-up limit with the distribution sent to the forecast API."""
        return PlacementDelay(
            support=self.support, weights=self.weights, valid_horizon_minutes=self.horizon_minutes
        )


def _restricted_law(
    rows: list[tuple[float, bool]], horizon: int
) -> tuple[dict[int, float], float, float]:
    # Kaplan–Meier ties: installations precede censoring. An open receipt ends at
    # its last explicitly observed waiting time, never the current wall clock.
    counts: dict[float, list[int]] = defaultdict(lambda: [0, 0])
    for duration, occurred in rows:
        counts[min(duration, horizon)][0 if occurred and duration <= horizon else 1] += 1
    mass: dict[int, float] = defaultdict(float)
    remaining = len(rows)
    survival = 1.0
    last = 0.0
    areas = []
    for duration, (events, censored) in sorted(counts.items()):
        areas.append((duration - last) * survival)
        last = duration
        if events:
            atom = survival * events / remaining
            mass[ceil(duration)] += atom
            survival *= (remaining - events) / remaining
        remaining -= events + censored
        if not remaining and survival > 0 and duration < horizon:
            raise ValueError(
                "Follow-up ends before the requested horizon with unresolved placements"
            )
    if survival:
        mass[horizon] += survival
    # Keep exact physical time for the restricted mean, before integer-minute
    # discretization of the law sent to the H4 engine.
    areas.append((horizon - last) * survival)
    return mass, survival, fsum(areas)


def fit_placement_delays(
    receipts: Iterable[PlacementReceipt],
    *,
    unit_id: str,
    as_of: datetime,
    horizon_minutes: int,
    hospital_id: str | None = None,
) -> PlacementFit:
    """Return the law of min(placement delay, H), usable for forecasts up to H.

    Rows describe assigned bed cycles with all prerequisites observed. Estimates
    apply to that cohort, with non-informative censoring within the fitted unit.
    A point mass at H includes installations observed exactly at H and the tail.
    """
    origin = instant(as_of)
    if type(horizon_minutes) is not int or horizon_minutes < 1:
        raise ValueError("A positive integer horizon in minutes is required")
    versions: dict[tuple[str, str, int], PlacementReceipt] = {}
    for row in receipts:
        if row.available_at > origin:
            continue
        if hospital_id is not None and row.hospital_id != hospital_id:
            continue
        key = (row.hospital_id, row.cycle_id, row.version)
        other = versions.get(key)
        if other is not None:
            if other.model_dump(exclude={"available_at"}) != row.model_dump(
                exclude={"available_at"}
            ):
                raise ValueError("Conflicting placement receipt version")
            if other.available_at <= row.available_at:
                continue
        versions[key] = row
    latest: dict[tuple[str, str], PlacementReceipt] = {}
    for row in versions.values():
        cycle = row.hospital_id, row.cycle_id
        if cycle not in latest or latest[cycle].version < row.version:
            latest[cycle] = row
    latest = {key: row for key, row in latest.items() if row.unit_id == unit_id}
    if len({row.hospital_id for row in latest.values()}) != 1:
        raise ValueError("Placement calibration needs visible receipts from one hospital")
    if len({row.request_id for row in latest.values()}) != len(latest):
        raise ValueError("An admission request must identify a single assigned bed cycle")
    raw: list[tuple[float, bool]] = []
    placement: list[tuple[float, bool]] = []
    for row in latest.values():
        end = row.installed_at or row.observed_through
        observed = row.installed_at is not None
        raw.append(((end - row.bed_ready_at).total_seconds() / 60, observed))
        placement.append(((end - row.start).total_seconds() / 60, observed))
    mass, tail, mean = _restricted_law(placement, horizon_minutes)
    _, _, raw_mean = _restricted_law(raw, horizon_minutes)
    support = tuple(sorted(mass))
    return PlacementFit(
        support=support,
        weights=tuple(mass[t] for t in support),
        cycles=len(latest),
        observed_installations=sum(event for _, event in placement),
        horizon_minutes=horizon_minutes,
        probability_still_waiting_at_horizon=tail,
        placement_restricted_mean_minutes=mean,
        raw_restricted_mean_minutes=raw_mean,
    )
