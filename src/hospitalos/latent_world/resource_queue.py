"""Joint dispatch of individually identified transport teams and downstream beds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import Field, field_validator

from hospitalos.operational.contract import Closed, Identifier, instant

if TYPE_CHECKING:
    from .scenario_contract import ScenarioRequest

Array = NDArray[np.float64]
POLICY = "joint-dispatch-v1"


class SharedSlot(Closed):
    earliest_at: datetime
    compatible: Annotated[tuple[Identifier, ...], Field(min_length=1, max_length=16)]
    hold_minutes: Annotated[int, Field(strict=True, ge=1, le=525600)]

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


def free_at(windows: list[tuple[float, float]], at: float, duration: int) -> float:
    for start, end in windows:
        if at + duration <= start:
            break
        at = max(at, end)
    return at


def joint_start(
    calendar: Calendar, released: dict[str, float], needs: list[SharedSlot], at: float
) -> float:
    # Find the first common feasible instant. Never hold one resource while waiting
    # for the other. Each retry advances to the end of a finite occupied interval.
    while True:
        choices = [
            min(
                (free_at(calendar[i], max(at, released[i]), n.hold_minutes), i)
                for i in n.compatible
            )
            for n in needs
        ]
        start = max(t for t, _ in choices)
        if start == at:
            return at
        at = start


def match_batch(
    ordered: list[str],
    needs: dict[str, list[SharedSlot]],
    calendar: Calendar,
    released: dict[str, float],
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
                if released[i] <= start and free_at(calendar[i], start, slot.hold_minutes) == start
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
        return {"priority_unit": priority, "effects": effects, "examples": self.examples}


def allocate(req: ScenarioRequest, ready: dict[str, Array], priority: str | None) -> Allocation:
    inventory = req.shared_resources
    assert inventory is not None
    origin = req.origin.observed_at

    def minute(t: datetime) -> float:
        return (t - origin).total_seconds() / 60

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
    for sample in range(req.samples):
        released = dict.fromkeys(protected, 0.0)
        pending = set(needs)
        trace: list[dict[str, Any]] = []
        while pending:
            # Dispatch only the earliest feasible job. Priority resolves contention
            # among feasible jobs at that instant, without anticipating later demand.
            candidates = []
            for key in pending:
                t = float(ready[key][sample])
                start = joint_start(protected, released, needs[key], t)
                candidates.append((start, units[key] != priority, t, key))
            start = min(candidates)[0]
            ordered = [key for time, _, _, key in sorted(candidates) if time == start]
            batch = match_batch(ordered, needs, protected, released, start)
            if not batch:
                raise RuntimeError("No feasible allocation at the computed dispatch time")
            for key, ids in batch.items():
                pending.remove(key)
                eligible = float(ready[key][sample])
                exits[key][sample] = start
                for asset, slot in zip(ids, needs[key], strict=True):
                    end = start + slot.hold_minutes
                    released[asset] = end
                    if sample < 3:
                        trace.append(
                            {
                                "stay_id": key,
                                "asset_id": asset,
                                "eligible_min": eligible,
                                "start_min": start,
                                "end_min": end,
                            }
                        )
        if sample < 3:
            examples.append(trace)
    return Allocation(exits, {k: exits[k] - ready[k] for k in needs}, examples)
