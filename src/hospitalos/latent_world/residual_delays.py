"""Dated, site-local duration fits for scenario replay. No process-global model state."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

import numpy as np
from numpy.typing import NDArray
from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, instant

if TYPE_CHECKING:
    from .scenario_contract import ScenarioRequest

Array = NDArray[np.float64]
Resource = Literal["transport", "smr", "cleaning"]
VERSION = "censored-weibull-v1"
BINS = 512
MIDPOINTS = (np.arange(BINS) + 0.5) / BINS


class DelayObservation(Closed):
    hospital_id: Identifier
    operation_id: Identifier
    resource: Resource
    started_at: datetime
    observed_until: datetime
    available_at: datetime
    status: Literal["completed", "right_censored"]

    @field_validator("started_at", "observed_until", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if not self.started_at < self.observed_until <= self.available_at:
            raise ValueError("Require positive follow-up observed before receipt")
        return self


class PendingSlot(Closed):
    """Still pending at census. No confirmed appointment exists for this leg."""

    requested_at: datetime
    earliest_at: datetime

    @field_validator("requested_at", "earliest_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class DelayLearning(Closed):
    history: Annotated[tuple[DelayObservation, ...], Field(min_length=1, max_length=4096)]

    def check(self, req: ScenarioRequest) -> None:
        origin = req.origin
        if req.shift_plan:
            raise ValueError("The recorded shift comparison requires confirmed slots")
        if any(
            r.hospital_id != origin.hospital_id
            or r.observed_until > origin.observed_at
            or r.available_at > origin.at
            for r in self.history
        ):
            raise ValueError("Require local history observed by census and available by decision")
        if len({(r.resource, r.operation_id) for r in self.history}) != len(self.history):
            raise ValueError("Supply one latest observation per resource and operation")
        needed: set[str] = set()
        for booking in req.departure_bookings:
            for resource, slot in booking.pending_slots():
                if (
                    slot.requested_at > origin.observed_at
                    or booking.available_at < origin.observed_at
                ):
                    raise ValueError(
                        "Pending status must be observed at census and known by decision"
                    )
                needed.add(resource)
        supplied = {r.resource for r in self.history}
        if req.bed_turnover and "cleaning" in supplied:
            needed.add("cleaning")
        if supplied != needed:
            raise ValueError("Match delay history to pending slots or a cleaning census")


def remaining_quantile(age: float, scale: float, shape: float, p: Array | float) -> Array:
    # Invert S(age+t)/S(age) without dividing two potentially tiny probabilities.
    e = -np.log1p(-np.asarray(p))
    if age == 0:
        return np.asarray(scale * e ** (1 / shape))
    return np.asarray(age * np.expm1(np.log1p(e / (age / scale) ** shape) / shape))


@dataclass(frozen=True)
class DurationLaw:
    scale_minutes: float
    shape: float
    completed: int
    right_censored: int
    longest_followup_minutes: float

    def remaining(self, age: float, p: Array | float) -> Array:
        return remaining_quantile(age, self.scale_minutes, self.shape, p)


def fit(rows: list[DelayObservation]) -> DurationLaw:
    """Profile out scale. Every observed duration contributes exposure, including censors."""
    times = np.array([(r.observed_until - r.started_at).total_seconds() / 60 for r in rows])
    events = np.array([r.status == "completed" for r in rows], dtype=bool)
    n = int(events.sum())
    if n < 5 or np.unique(times[events]).size < 2:
        raise ValueError("Need five completions with varying durations per learned resource")
    # Scaling by the longest exposure keeps the profile score finite.
    longest = float(times.max())
    logs = np.log(times / longest)
    mean_event_log = logs[events].mean()
    low, high = 0.25, 8.0
    for _ in range(48):
        k = (low + high) / 2
        w = np.exp(k * logs)
        if 1 / k + mean_event_log > np.dot(w, logs) / w.sum():
            low = k
        else:
            high = k
    shape = (low + high) / 2
    scale = longest * (np.exp(shape * logs).sum() / n) ** (1 / shape)
    return DurationLaw(float(scale), shape, n, len(rows) - n, longest)


def uniform(seed: int, sample: int, *key: str | int) -> float:
    """Address each draw by identity, independently of dispatch order, plan and horizon."""
    data = json.dumps([VERSION, seed, sample, *key]).encode()
    bits = int.from_bytes(hashlib.sha256(data).digest()[:8], "big") >> 12
    return (bits + 0.5) / 2**52


@dataclass(frozen=True)
class PendingLaw:
    support: Array
    draws: Array


@dataclass(frozen=True)
class DelayModel:
    laws: dict[str, DurationLaw]
    pending: dict[tuple[str, str], PendingLaw]
    report: dict[str, Any]


def learn(req: ScenarioRequest) -> DelayModel | None:
    data = req.delay_learning
    if data is None:
        return None
    rows = sorted(data.history, key=lambda r: (r.resource, r.operation_id))
    laws: dict[str, DurationLaw] = {
        k: fit([r for r in rows if r.resource == k]) for k in sorted({r.resource for r in rows})
    }
    observed = req.origin.observed_at
    estimates: list[dict[str, Any]] = []

    def estimate(
        resource: str, unit: str, key: str, start: datetime, earliest: datetime | None = None
    ) -> float:
        age = (observed - start).total_seconds() / 60
        law = laws[resource]
        q = law.remaining(age, np.array([0.1, 0.5, 0.9]))
        if earliest is not None:
            q = np.maximum(q, (earliest - observed).total_seconds() / 60)
        estimates.append(
            {
                "resource": resource,
                **({"earliest_at": earliest.isoformat()} if earliest else {}),
                "unit_id": unit,
                "subject_id": key,
                "elapsed_minutes": age,
                "remaining_p10_p50_p90_minutes": q.tolist(),
                "extrapolates": bool(age + q[2] > law.longest_followup_minutes),
            }
        )
        return age

    pending: dict[tuple[str, str], PendingLaw] = {}
    units = {s.id: s.unit_id for s in req.stays}
    for booking in req.departure_bookings:
        for resource, slot in booking.pending_slots():
            key = (booking.stay_id, resource)
            age = estimate(
                resource,
                units[booking.stay_id],
                booking.stay_id,
                slot.requested_at,
                slot.earliest_at,
            )
            support = laws[resource].remaining(age, MIDPOINTS)
            indices = [int(BINS * uniform(req.seed, i, "slot", *key)) for i in range(req.samples)]
            pending[key] = PendingLaw(support, support[indices])
    if req.bed_turnover:
        for job in req.bed_turnover.jobs:
            if job.started_at is not None and job.expected_ready_at is None:
                estimate("cleaning", job.unit_id, job.bed_id, job.started_at)
    report = {
        "method": VERSION,
        "slot_bins": BINS,
        "resources": {k: asdict(v) for k, v in laws.items()},
        "estimates_at_census": estimates,
        "latest_receipt": max(r.available_at for r in rows).isoformat(),
    }
    return DelayModel(laws, pending, report)
