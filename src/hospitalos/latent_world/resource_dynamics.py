"""Local service and background demand laws for paired dispatch replays."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any

import numpy as np
from pydantic import Field, field_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .residual_delays import DelayObservation, DurationLaw, fit, uniform

if TYPE_CHECKING:
    from .scenario_contract import ScenarioRequest

VERSION = "occupancy-demand-v1"
ARRIVAL_HOURS = 24
Count = Annotated[int, Field(strict=True, ge=0, le=100000)]
Compatible = Annotated[tuple[Identifier, ...], Field(max_length=16)]


class ActiveUse(Closed):
    asset_id: Identifier
    started_at: datetime

    @field_validator("started_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class WaitingRequest(Closed):
    id: Identifier
    stream_id: Identifier
    ready_at: datetime

    @field_validator("ready_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class DemandDay(Closed):
    hospital_id: Identifier
    day_utc: date
    # null means missing coverage, zero means observed with no requests.
    counts: Annotated[tuple[Count | None, ...], Field(min_length=24, max_length=24)]
    available_at: datetime

    @field_validator("available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Suspension(Closed):
    start_at: datetime
    end_at: datetime
    available_at: datetime

    @field_validator("start_at", "end_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class DemandStream(Closed):
    """Requests ready for dispatch outside the modeled patient census."""

    id: Identifier
    transport: Compatible = ()
    smr: Compatible = ()
    history: Annotated[tuple[DemandDay, ...], Field(min_length=1, max_length=366)]

    suspensions: Annotated[tuple[Suspension, ...], Field(max_length=32)] = ()

    def legs(self) -> dict[str, tuple[str, ...]]:
        return {k: ids for k, ids in (("transport", self.transport), ("smr", self.smr)) if ids}


class ResourceLearning(Closed):
    observed_at: datetime
    service_history: Annotated[tuple[DelayObservation, ...], Field(min_length=1, max_length=4096)]
    waiting: Annotated[tuple[WaitingRequest, ...], Field(max_length=64)] = ()
    active: Annotated[tuple[ActiveUse, ...], Field(max_length=64)] = ()
    streams: Annotated[tuple[DemandStream, ...], Field(max_length=8)] = ()

    @field_validator("observed_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    def check(self, req: ScenarioRequest) -> None:
        inventory = req.shared_resources
        origin = req.origin
        if not inventory or not origin.observed_at <= self.observed_at <= inventory.available_at:
            raise ValueError("Require a dated shared inventory observed between census and receipt")
        assets = {a.id: a for a in inventory.assets}
        needed = {
            kind
            for b in req.departure_bookings
            for kind, slot in b.shared_slots()
            if slot.hold_minutes == "learned"
        }
        if len({a.asset_id for a in self.active}) != len(self.active):
            raise ValueError("Duplicate active occupation")
        for active in self.active:
            asset = assets.get(active.asset_id)
            if asset is None or active.started_at > self.observed_at:
                raise ValueError(
                    "Require a known asset already in use at the inventory observation"
                )
            if any(b.end_at > active.started_at for b in asset.blocks):
                raise ValueError(
                    "An uncertain active release cannot overlap or precede a protected block"
                )
            needed.add(asset.kind)
        if len({s.id for s in self.streams}) != len(self.streams):
            raise ValueError("Duplicate demand stream")
        if len({w.id for w in self.waiting}) != len(self.waiting) or any(
            w.stream_id not in {s.id for s in self.streams} or w.ready_at > self.observed_at
            for w in self.waiting
        ):
            raise ValueError(
                "Require distinct waiting requests known at inventory with a declared stream"
            )
        for stream in self.streams:
            if not stream.legs():
                raise ValueError("Background demand requires at least one resource")
            for kind, ids in stream.legs().items():
                if len(set(ids)) != len(ids) or any(
                    i not in assets or assets[i].kind != kind for i in ids
                ):
                    raise ValueError("Invalid background resource compatibility")
                needed.add(kind)
            if len({d.day_utc for d in stream.history}) != len(stream.history):
                raise ValueError("Duplicate demand exposure day")
            last = origin.at
            for pause in sorted(stream.suspensions, key=lambda p: p.start_at):
                if (
                    pause.available_at > origin.at
                    or pause.start_at < last
                    or pause.end_at <= pause.start_at
                ):
                    raise ValueError("Require disjoint future suspensions known at decision")
                last = pause.end_at
            for day in stream.history:
                hours = [h for h, c in enumerate(day.counts) if c is not None]
                if not hours or day.hospital_id != origin.hospital_id:
                    raise ValueError("Require observed local demand exposure")
                if day.day_utc > self.observed_at.date() or (
                    day.day_utc == self.observed_at.date() and max(hours) >= self.observed_at.hour
                ):
                    raise ValueError("Demand counts must cover completed hours known by decision")
                end = datetime.combine(
                    day.day_utc, datetime.min.time(), tzinfo=self.observed_at.tzinfo
                ) + timedelta(hours=max(hours) + 1)
                if not end <= day.available_at <= origin.at:
                    raise ValueError("Demand counts must cover completed hours known by decision")
        if {r.resource for r in self.service_history} != needed:
            raise ValueError("Supply service history for exactly the learned occupation types")
        if len({(r.resource, r.operation_id) for r in self.service_history}) != len(
            self.service_history
        ):
            raise ValueError("Duplicate occupation in service history")
        if any(
            r.hospital_id != origin.hospital_id
            or r.observed_until > self.observed_at
            or r.available_at > origin.at
            for r in self.service_history
        ):
            raise ValueError(
                "Require local occupation history observed by inventory and known by decision"
            )


@dataclass(frozen=True)
class DemandLaw:
    exposure_hours: int
    requests: int
    rates_utc: tuple[float, ...]


def fit_demand(stream: DemandStream) -> DemandLaw:
    counts = np.zeros(24)
    exposure = np.zeros(24)
    for day in stream.history:
        for hour, value in enumerate(day.counts):
            if value is not None:
                counts[hour] += value
                exposure[hour] += 1
    # One hour of pooled exposure regularizes each UTC hour, including missing hours.
    pooled = counts.sum() / exposure.sum()
    rates = (counts + pooled) / (exposure + 1)
    return DemandLaw(int(exposure.sum()), int(counts.sum()), tuple(float(x) for x in rates))


@dataclass(frozen=True)
class Arrival:
    key: str
    stream: str
    minute: float


@dataclass(frozen=True)
class Dynamics:
    laws: dict[str, DurationLaw]
    arrivals: tuple[tuple[Arrival, ...], ...]
    report: dict[str, Any]

    # Request-local only. Reuse the same draws across plans without retaining
    # site or job identifiers in a process-wide cache.
    _durations: dict[tuple[int, int, str, str, str, float], float] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def duration(
        self, seed: int, sample: int, kind: str, source: str, key: str, age: float = 0
    ) -> float:
        # The same job keeps its service draw across plans, even on a different asset.
        identity = (seed, sample, kind, source, key, age)
        if identity not in self._durations:
            u = uniform(seed, sample, VERSION, kind, source, key)
            self._durations[identity] = float(self.laws[kind].remaining(age, u))
        return self._durations[identity]


def sample_arrivals(
    req: ScenarioRequest, start: datetime, laws: dict[str, DemandLaw]
) -> tuple[tuple[Arrival, ...], ...]:
    stop = req.origin.at + timedelta(hours=ARRIVAL_HOURS)
    paths: list[list[Arrival]] = [[] for _ in range(req.samples)]
    assert req.resource_learning is not None

    def minute(t: datetime) -> float:
        return (t - req.origin.observed_at).total_seconds() / 60

    pauses = {
        s.id: [(minute(p.start_at), minute(p.end_at)) for p in s.suspensions]
        for s in req.resource_learning.streams
    }
    expected = 0.0
    generated = np.zeros(req.samples, dtype=np.int64)
    while start < stop:
        hour = start.replace(minute=0, second=0, microsecond=0)
        end = min(stop, hour + timedelta(hours=1))
        span = (end - start).total_seconds() / 60
        offset = minute(start)
        for stream, law in sorted(laws.items()):
            # A fully suspended interval needs no draws. For partial suspensions
            # thin the original sample to preserve every unaffected arrival.
            if any(a <= offset and minute(end) <= b for a, b in pauses[stream]):
                continue
            mean = law.rates_utc[hour.hour] * span / 60
            expected += mean
            if expected > 64 + 1e-9:
                raise ValueError(
                    "Replay budget exceeded (64 expected background requests per path)"
                )
            # Separate streams and hours so changing one history does not shift other draws.
            key = f"{VERSION}|{req.seed}|{stream}|{hour.isoformat()}"
            generator = np.random.PCG64(
                int.from_bytes(hashlib.sha256(key.encode()).digest()[:16], "big")
            )
            # Separate times from counts to preserve the prefix when adding samples.
            rng = np.random.Generator(generator)
            clock = np.random.Generator(generator.jumped())
            counts = rng.poisson(mean, req.samples)
            generated += counts
            if np.any(generated > 128):
                raise ValueError("Replay budget exceeded (128 realized background requests)")
            for path, count in zip(paths, counts, strict=True):
                if not count:
                    continue
                for i, when in enumerate(sorted(clock.uniform(offset, offset + span, int(count)))):
                    if any(a <= when < b for a, b in pauses[stream]):
                        continue
                    # '@' cannot occur in a census identifier.
                    path.append(Arrival(f"@{stream}/{hour.isoformat()}/{i}", stream, float(when)))
        start = end
    return tuple(tuple(sorted(path, key=lambda a: (a.minute, a.key))) for path in paths)


def learn_resources(req: ScenarioRequest) -> Dynamics | None:
    data = req.resource_learning
    if data is None:
        return None
    inventory = req.shared_resources
    assert inventory is not None
    kinds = {a.id: a.kind for a in inventory.assets}
    rows = sorted(data.service_history, key=lambda r: (r.resource, r.operation_id))
    laws: dict[str, DurationLaw] = {
        k: fit([r for r in rows if r.resource == k]) for k in sorted({r.resource for r in rows})
    }
    demand = {s.id: fit_demand(s) for s in data.streams}
    active = []
    for use in data.active:
        age = (data.observed_at - use.started_at).total_seconds() / 60
        law = laws[kinds[use.asset_id]]
        q = law.remaining(age, np.array([0.1, 0.5, 0.9]))
        active.append(
            {
                "asset_id": use.asset_id,
                "elapsed_minutes": age,
                "remaining_minutes": q.tolist(),
                "extrapolates": bool(age + q[-1] > law.longest_followup_minutes),
            }
        )
    report = {
        "model": {
            "method": VERSION,
            "arrival_hours": ARRIVAL_HOURS,
            "service": {
                k: {**asdict(v), "median_minutes": float(v.remaining(0, 0.5))}
                for k, v in laws.items()
            },
            "demand": {k: asdict(v) for k, v in sorted(demand.items())},
        },
        "observed_at": data.observed_at.isoformat(),
        "active": active,
        "waiting_at_inventory": len(data.waiting),
        "suspensions": [
            {"stream_id": s.id, **p.model_dump(mode="json")}
            for s in data.streams
            for p in s.suspensions
        ],
        "latest_history_receipt": max(
            [r.available_at for r in rows]
            + [d.available_at for s in data.streams for d in s.history]
        ).isoformat(),
    }
    return Dynamics(laws, sample_arrivals(req, data.observed_at, demand), report)
