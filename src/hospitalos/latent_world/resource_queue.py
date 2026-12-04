"""Joint dispatch of individually identified transport teams and downstream beds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from heapq import heapify, heappop, heappush
from typing import TYPE_CHECKING, Annotated, Any, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import Field, field_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .resource_dynamics import Dynamics, learn_resources
from .resource_paths import ResourcePaths, Use

if TYPE_CHECKING:
    from .scenario_contract import ScenarioRequest

Array = NDArray[np.float64]
POLICY = "joint-dispatch-v1"


class SharedSlot(Closed):
    earliest_at: datetime
    compatible: Annotated[tuple[Identifier, ...], Field(min_length=1, max_length=16)]
    hold_minutes: Annotated[int, Field(strict=True, ge=1, le=525600)] | Literal["learned"]

    @field_validator("earliest_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Block(Closed):
    start_at: datetime
    end_at: datetime
    reason: Literal["confirmed", "unavailable"]

    @field_validator("start_at", "end_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Asset(Closed):
    id: Identifier
    kind: Literal["transport", "smr"]
    blocks: Annotated[tuple[Block, ...], Field(max_length=64)] = ()


class Inventory(Closed):
    hospital_id: Identifier
    available_at: datetime
    assets: Annotated[tuple[Asset, ...], Field(min_length=1, max_length=64)]
    compare_priorities: Annotated[tuple[Identifier, ...], Field(max_length=8)] = ()

    @field_validator("available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    def check(self, req: ScenarioRequest) -> None:
        if (
            self.hospital_id != req.origin.hospital_id
            or self.available_at > req.origin.at
            or req.shift_plan
        ):
            raise ValueError(
                "Require a known local inventory outside the recorded shift comparison"
            )
        kinds = {a.id: a.kind for a in self.assets}
        if len(kinds) != len(self.assets):
            raise ValueError("Duplicate resource identity")
        for asset in self.assets:
            last = None
            for block in sorted(asset.blocks, key=lambda b: b.start_at):
                if block.end_at <= block.start_at or (last is not None and block.start_at < last):
                    raise ValueError("Invalid or overlapping protected commitments")
                last = block.end_at
        units = {s.id: s.unit_id for s in req.stays}
        involved = set()
        for b in req.departure_bookings:
            for kind, slot in b.shared_slots():
                involved.add(units[b.stay_id])
                if slot.earliest_at < req.origin.at:
                    raise ValueError("Shared dispatch must start at or after the decision")
                if len(set(slot.compatible)) != len(slot.compatible) or any(
                    kinds.get(i) != kind for i in slot.compatible
                ):
                    raise ValueError("Require distinct compatible resources of the requested type")
                if any(o.resource == kind for o in b.offers):
                    raise ValueError("Dedicated offers cannot replace a shared leg")
        priorities = set(self.compare_priorities)
        if not involved or priorities - involved or len(priorities) != len(self.compare_priorities):
            raise ValueError("Require shared demand and distinct participating priority units")


Calendar = dict[str, list[tuple[float, float]]]


def fits(
    windows: list[tuple[float, float]], start: float, duration: int | Literal["learned"]
) -> bool:
    # Unknown service has no guaranteed upper bound. Its future draw must never
    # decide whether a job fits before a protected commitment.
    if duration == "learned":
        return not windows or start >= windows[-1][1]
    end = start + duration
    return all(end <= left or start >= right for left, right in windows)


def match_batch(
    ordered: list[str],
    needs: dict[str, list[SharedSlot]],
    calendar: Calendar,
    busy: set[str],
    start: float,
) -> dict[str, list[str]]:
    """Admit in policy order. Reassign simultaneous flexible jobs when possible.

    Each leg has disjoint asset types. Augment the matching for all legs on a
    copy, committing only if the entire stay fits. Earlier jobs remain admitted.
    """
    choices: dict[tuple[str, int], list[str]] = {}
    owners: dict[str, tuple[str, int]] = {}

    def place(leg: tuple[str, int], trial: dict[str, tuple[str, int]], seen: set[str]) -> bool:
        for asset in choices[leg]:
            if asset in seen:
                continue
            seen.add(asset)
            if asset not in trial or place(trial[asset], trial, seen):
                trial[asset] = leg
                return True
        return False

    admitted = []
    for key in ordered:
        trial = owners.copy()
        for index, slot in enumerate(needs[key]):
            leg = (key, index)
            choices[leg] = sorted(
                i
                for i in slot.compatible
                if i not in busy and fits(calendar[i], start, slot.hold_minutes)
            )
            if not place(leg, trial, set()):
                break
        else:
            owners = trial
            admitted.append(key)
    assigned = {leg: asset for asset, leg in owners.items()}
    return {key: [assigned[key, i] for i in range(len(needs[key]))] for key in admitted}


@dataclass
class Allocation:
    exits: dict[str, Array]
    waits: dict[str, Array]
    examples: list[list[dict[str, Any]]]
    paths: ResourcePaths | None = None

    def report(
        self, req: ScenarioRequest, reference: Allocation, priority: str | None
    ) -> dict[str, Any]:
        units = {s.id: s.unit_id for s in req.stays}
        effects = []
        for unit in sorted({units[k] for k in self.exits}):
            keys = [k for k in self.exits if units[k] == unit]
            wait = sum((self.waits[k] for k in keys), np.zeros(req.samples))
            delta = sum((self.exits[k] - reference.exits[k] for k in keys), np.zeros(req.samples))
            stop = req.origin.lag_minutes + 60 * req.horizon_hours
            count = sum(float((self.exits[k] < stop).mean()) for k in keys)
            baseline = sum(float((reference.exits[k] < stop).mean()) for k in keys)
            effects.append(
                {
                    "unit_id": unit,
                    "requests": len(keys),
                    "expected_exits": count,
                    "reference_exits": baseline,
                    "mean_wait_minutes": float(wait.mean()),
                    "added_minutes": float(delta.mean()),
                    "probability_later": float((delta > 0).mean()),
                }
            )
        return {
            "priority_unit": priority,
            "effects": effects,
            "examples": self.examples,
            **(
                {"resource_steps": self.paths.report(reference.paths)}
                if self.paths and reference.paths
                else {}
            ),
        }


def allocate(
    req: ScenarioRequest,
    ready: dict[str, Array],
    priority: str | None,
    dynamics: Dynamics | None = None,
) -> Allocation:
    inventory = req.shared_resources
    assert inventory is not None
    origin = req.origin.observed_at

    def minute(t: datetime) -> float:
        return (t - origin).total_seconds() / 60

    last_minute = minute(datetime.max.replace(tzinfo=origin.tzinfo))

    def release(start: float, duration: float) -> float:
        end = start + duration
        if not start < end < last_minute:
            raise ValueError("Occupation outside representable replay calendar")
        return end

    protected = {
        a.id: sorted((minute(b.start_at), minute(b.end_at)) for b in a.blocks)
        for a in inventory.assets
    }
    units = {s.id: s.unit_id for s in req.stays}
    needs = {
        b.stay_id: [slot for _, slot in b.shared_slots()]
        for b in req.departure_bookings
        if b.shared_slots()
    }
    exits = {k: np.empty(req.samples) for k in needs}
    examples: list[list[dict[str, Any]]] = []
    data = req.resource_learning
    dynamics = dynamics or learn_resources(req)
    paths = ResourcePaths(req, protected) if dynamics else None
    kinds = {a.id: a.kind for a in inventory.assets}
    templates = (
        {
            stream.id: [
                SharedSlot(earliest_at=data.observed_at, compatible=ids, hold_minutes="learned")
                for ids in stream.legs().values()
            ]
            for stream in data.streams
        }
        if data
        else {}
    )
    # A protected end can unblock a job only on a compatible asset. Unknown
    # occupations cannot use gaps, so only the final end matters on those assets.
    relevant: set[str] = set()
    wakeups: set[float] = set()
    for slots in (*needs.values(), *templates.values()):
        for slot in slots:
            for asset in slot.compatible:
                relevant.add(asset)
                windows = protected[asset]
                if slot.hold_minutes == "learned":
                    windows = windows[-1:]
                wakeups.update(end for _, end in windows)
    for sample in range(req.samples):
        jobs = needs.copy()
        eligible = {key: float(ready[key][sample]) for key in needs}
        external = {}
        uses: list[Use] = []
        waits: list[tuple[float, float, bool]] = []
        inherited: set[str] = set()
        first_event = minute(data.observed_at) if data else 0.0
        trace: list[dict[str, Any]] = []
        released: dict[str, float] = {}
        if dynamics and data:
            for request in data.waiting:
                key = f"@waiting/{request.id}"
                inherited.add(key)
                jobs[key] = templates[request.stream_id]
                eligible[key] = minute(request.ready_at)
                external[key] = request.stream_id
            for arrival in dynamics.arrivals[sample]:
                jobs[arrival.key] = templates[arrival.stream]
                eligible[arrival.key] = arrival.minute
                external[arrival.key] = arrival.stream
            for active in data.active:
                asset = active.asset_id
                age = (data.observed_at - active.started_at).total_seconds() / 60
                end = release(
                    first_event,
                    dynamics.duration(req.seed, sample, kinds[asset], "active", asset, age),
                )
                released[asset] = end
                uses.append(Use(asset, minute(active.started_at), end, inherited=True))
                if sample < 3:
                    trace.append(
                        {
                            "source": "active",
                            "asset_id": asset,
                            "start_min": minute(active.started_at),
                            "end_min": end,
                        }
                    )
        # Only releases, arrivals and protected window ends can make a job feasible.
        # The event clock sees future times. The dispatch policy sees only the
        # current queue, currently busy identities and the known calendar.
        events = list(
            {max(first_event, t) for t in eligible.values()} | set(released.values()) | wakeups
        )
        heapify(events)
        pending = set(jobs)
        while pending:
            if not events:
                raise RuntimeError("No release event for pending shared demand")
            start = heappop(events)
            while events and events[0] == start:
                heappop(events)
            if start < first_event:
                continue
            busy = {asset for asset, end in released.items() if end > start}
            if relevant <= busy:
                continue
            ordered = sorted(
                (key for key in pending if eligible[key] <= start),
                key=lambda key: (
                    priority is not None and units.get(key) != priority,
                    eligible[key],
                    key,
                ),
            )
            if not ordered:
                continue
            batch = match_batch(ordered, jobs, protected, busy, start)
            for key, ids in batch.items():
                pending.remove(key)
                if key in external:
                    waits.append((eligible[key], start, key in inherited))
                else:
                    exits[key][sample] = start
                for asset, slot in zip(ids, jobs[key], strict=True):
                    if slot.hold_minutes == "learned":
                        assert dynamics is not None
                        duration = dynamics.duration(req.seed, sample, kinds[asset], "job", key)
                    else:
                        duration = float(slot.hold_minutes)
                    end = release(start, duration)
                    released[asset] = end
                    heappush(events, end)
                    if paths:
                        uses.append(Use(asset, start, end))
                    if sample < 3:
                        identity = (
                            {
                                "source": "external",
                                "stream_id": external[key],
                                "request_id": key,
                                "inherited": key in inherited,
                            }
                            if key in external
                            else {"stay_id": key}
                        )
                        trace.append(
                            {
                                **identity,
                                "asset_id": asset,
                                "eligible_min": eligible[key],
                                "start_min": start,
                                "end_min": end,
                            }
                        )
        if paths:
            paths.observe(uses, waits)
        if sample < 3:
            examples.append(trace)
    return Allocation(exits, {k: exits[k] - ready[k] for k in needs}, examples, paths)
