"""Paired whole-hour staffing scenarios for a network of units.

Stationary staff exclude all named mobiles. Each mobile has one home shift shared
by every plan. Each draw describes all units and people jointly. A plan replaces
part of a home assignment, and the physical minute loss of the network is scored
with exactly the coverage rule used by the cockpit.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from math import fsum
from typing import Annotated, Self

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from hospitalos.decision_support.contracts import Skill
from hospitalos.decision_support.resources import coverage

from .contract import Closed, Identifier, instant

Count = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(ge=1)]
Minute = Annotated[StrictInt, Field(ge=1, le=60)]
CellKey = tuple[str, Skill, int]


class UnitScope(Closed):
    unit_id: Identifier
    reference_beds: Count
    reference_staff: dict[Skill, Count] = Field(default_factory=dict)
    minimum_staff: dict[Skill, tuple[Count, ...]] = Field(default_factory=dict)


class MobileRoster(Closed):
    resource_id: Identifier
    skill: Skill
    home_unit: Identifier
    eligible_units: tuple[Identifier, ...]
    start_hour: Count
    end_hour: Positive


class NetworkOrigin(Closed):
    as_of: datetime
    hours: Annotated[StrictInt, Field(ge=1, le=24)]
    units: Annotated[tuple[UnitScope, ...], Field(min_length=2)]
    mobiles: tuple[MobileRoster, ...] = ()

    @field_validator("as_of")
    @classmethod
    def whole_hour(cls, value: datetime) -> datetime:
        value = instant(value)
        if value.minute or value.second or value.microsecond:
            raise ValueError("The native coverage grid starts on a whole hour")
        return value

    @model_validator(mode="after")
    def consistent_rosters(self) -> Self:
        unit_ids = {u.unit_id for u in self.units}
        if len(unit_ids) != len(self.units):
            raise ValueError("Duplicate unit in origin")
        if len(self.mobiles) != len({m.resource_id for m in self.mobiles}):
            raise ValueError("Duplicate mobile in origin")
        for u in self.units:
            if any(len(floor) != self.hours for floor in u.minimum_staff.values()):
                raise ValueError("A staffing floor must span the complete horizon")
        for m in self.mobiles:
            if m.home_unit not in unit_ids or not set(m.eligible_units) <= unit_ids:
                raise ValueError("Unknown home or eligible unit")
            if not m.start_hour < m.end_hour <= self.hours:
                raise ValueError("Mobile shift outside forecast horizon")
        return self


class CoverageCell(Closed):
    unit_id: Identifier
    skill: Skill
    hour: Count
    base_minutes: Count
    stationary_staff: Count
    tasks: tuple[tuple[Minute, Positive], ...] = ()


class MobileRealization(Closed):
    resource_id: Identifier
    present_hours: tuple[StrictBool, ...]
    travel_hours: Count = 0


class NetworkScenario(Closed):
    scenario_id: Identifier
    weight: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
    cells: Annotated[tuple[CoverageCell, ...], Field(min_length=1)]
    mobile_states: tuple[MobileRealization, ...] = ()
    # Care remaining outside a ward while waiting for admission. Its shift cannot cover it.
    waiting_minutes: dict[str, tuple[Count, ...]] = Field(default_factory=dict)


class Redeployment(Closed):
    resource_id: Identifier
    from_unit: Identifier
    to_unit: Identifier
    start_hour: Count
    end_hour: Positive


class StaffingPlan(Closed):
    plan_id: Identifier
    moves: tuple[Redeployment, ...] = ()


class ScenarioImpact(Closed):
    scenario_id: str
    weight: float
    uncovered_minutes: int
    gain_minutes: int


class UnitImpact(Closed):
    unit_id: str
    reference_beds: int
    expected_uncovered_minutes: float
    expected_gain_minutes: float
    uncovered_minutes_per_origin_bed: float | None
    probability_worse: float
    hourly_uncovered_minutes: tuple[float, ...]
    reference_staff: dict[Skill, int]
    hourly_staff_change: dict[Skill, tuple[float, ...]]
    hourly_staff_change_per_origin_staff: dict[Skill, tuple[float, ...] | None]


class PlanImpact(Closed):
    plan_id: str
    admissible: bool
    expected_uncovered_minutes: float
    expected_gain_minutes: float
    probability_worse: float
    additional_floor_breach_probability: float
    missing_donor_floors: tuple[tuple[str, Skill], ...]
    native_lending_violations: tuple[str, ...] = ()
    units: tuple[UnitImpact, ...]
    scenarios: tuple[ScenarioImpact, ...]


class NetworkAssessment(Closed):
    as_of: datetime
    selected_plan_id: str
    plans: tuple[PlanImpact, ...]


def _itinerary(origin: NetworkOrigin, plan: StaffingPlan) -> dict[str, list[str]]:
    roster = {m.resource_id: m for m in origin.mobiles}
    assigned = {m.resource_id: [m.home_unit] * origin.hours for m in origin.mobiles}
    for move in plan.moves:
        m = roster.get(move.resource_id)
        if m is None or move.from_unit != m.home_unit or move.to_unit not in m.eligible_units:
            raise ValueError("Move must reassign an eligible mobile from its home shift")
        if move.to_unit == m.home_unit:
            raise ValueError("Destination must differ from the donor")
        if not m.start_hour <= move.start_hour < move.end_hour <= m.end_hour:
            raise ValueError("Move falls outside the mobile's home shift")
        for hour in range(move.start_hour, move.end_hour):
            if assigned[m.resource_id][hour] != m.home_unit:
                raise ValueError("Overlapping assignments for one mobile")
            assigned[m.resource_id][hour] = move.to_unit
    return assigned


def _present(
    origin: NetworkOrigin, draw: NetworkScenario, itinerary: dict[str, list[str]]
) -> Counter[CellKey]:
    """One location per present mobile-hour, zero while travelling.

    Absence means off the network; re-entry begins at home. A change of
    destination starts a full trip, including the journey back to the donor.
    The scheduled end of a shift is an exclusive bound on counted staff.
    """
    attendance = {r.resource_id: r for r in draw.mobile_states}
    count: Counter[CellKey] = Counter()
    for m in origin.mobiles:
        realization = attendance[m.resource_id]
        previous = m.home_unit
        remaining = 0
        for h in range(m.start_hour, m.end_hour):
            if not realization.present_hours[h]:
                previous, remaining = m.home_unit, 0
                continue
            target = itinerary[m.resource_id][h]
            if target != previous:
                previous, remaining = target, realization.travel_hours
            if remaining:
                remaining -= 1
            else:
                count[target, m.skill, h] += 1
    return count


def assess_network(
    origin: NetworkOrigin, scenarios: Sequence[NetworkScenario], plans: Sequence[StaffingPlan]
) -> NetworkAssessment:
    """Rank candidate plans by the expected sum of absolute uncovered staff-minutes.

    The reference keeps every inherited home assignment, including uncertain
    attendance. A declared floor excludes a plan only when some supported draw
    loses additional coverage below that floor relative to the paired reference.
    An unknown donor floor excludes a loan; an explicitly known zero permits it.
    Zero reference beds preserve absolute loss and have no per-bed indicator.
    """
    if not scenarios or len({s.scenario_id for s in scenarios}) != len(scenarios):
        raise ValueError("Nonempty scenarios with unique IDs required")
    if len({"no_op", *(p.plan_id for p in plans)}) != len(plans) + 1:
        raise ValueError("Duplicate or reserved plan ID")
    baseline = StaffingPlan(plan_id="no_op")
    base_itinerary = _itinerary(origin, baseline)
    unit_index = {u.unit_id: i for i, u in enumerate(origin.units)}
    skills = {c.skill for c in scenarios[0].cells} | {m.skill for m in origin.mobiles}
    skills |= {skill for u in origin.units for skill in u.minimum_staff}
    expected = {(u, skill, h) for u in unit_index for skill in skills for h in range(origin.hours)}
    mobile_ids = {m.resource_id for m in origin.mobiles}
    base_counts = []
    for draw in scenarios:
        keys = {(c.unit_id, c.skill, c.hour) for c in draw.cells}
        if keys != expected or len(keys) != len(draw.cells):
            raise ValueError("Every draw needs one observation per unit, skill and hour")
        if (
            len(draw.mobile_states) != len(mobile_ids)
            or {r.resource_id for r in draw.mobile_states} != mobile_ids
            or any(len(r.present_hours) != origin.hours for r in draw.mobile_states)
        ):
            raise ValueError("Every mobile requires one attendance vector spanning the horizon")
        if draw.waiting_minutes and (
            set(draw.waiting_minutes) != set(unit_index)
            or any(len(v) != origin.hours for v in draw.waiting_minutes.values())
        ):
            raise ValueError("Waiting care must cover every unit and every forecast hour")
        base_counts.append(_present(origin, draw, base_itinerary))
    mobile_skills = {m.resource_id: m.skill for m in origin.mobiles}
    scale = max(s.weight for s in scenarios)
    total_weight = fsum(s.weight / scale for s in scenarios)
    weights = [(s.weight / scale) / total_weight for s in scenarios]
    base_losses: list[list[int]] = []
    impacts = []
    for plan in (baseline, *plans):
        itinerary = _itinerary(origin, plan)
        missing_floors = {
            (move.from_unit, mobile_skills[move.resource_id])
            for move in plan.moves
            if mobile_skills[move.resource_id]
            not in origin.units[unit_index[move.from_unit]].minimum_staff
        }
        means = [[0.0] * origin.hours for _ in origin.units]
        staff_change = [
            {skill: [0.0] * origin.hours for skill in sorted(skills)} for _ in origin.units
        ]
        gain = [0.0] * len(origin.units)
        unit_worse = [0.0] * len(origin.units)
        floor_risk = 0.0
        worsens_floor = False
        outcomes = []
        for i, (draw, weight) in enumerate(zip(scenarios, weights, strict=True)):
            counts = base_counts[i] if plan is baseline else _present(origin, draw, itinerary)
            losses = [0] * len(origin.units)
            for uid, waiting in draw.waiting_minutes.items():
                u = unit_index[uid]
                losses[u] = sum(waiting)
                for hour, minutes in enumerate(waiting):
                    means[u][hour] += weight * minutes
            breached = False
            for cell in draw.cells:
                u = unit_index[cell.unit_id]
                key = (cell.unit_id, cell.skill, cell.hour)
                staff_change[u][cell.skill][cell.hour] += weight * (
                    counts[key] - base_counts[i][key]
                )
                staff = cell.stationary_staff + counts[key]
                loss = coverage(cell.base_minutes, list(cell.tasks), staff).uncovered_minutes
                losses[u] += loss
                means[u][cell.hour] += weight * loss
                floor = origin.units[u].minimum_staff.get(cell.skill)
                if (
                    floor is not None
                    and staff < floor[cell.hour]
                    and counts[key] < base_counts[i][key]
                ):
                    breached = True
            if plan is baseline:
                base_losses.append(losses)
            paired = [before - after for before, after in zip(base_losses[i], losses, strict=True)]
            for u, change in enumerate(paired):
                gain[u] += weight * change
                unit_worse[u] += weight * (change < 0)
            floor_risk += weight * breached
            worsens_floor |= breached
            outcomes.append(
                ScenarioImpact(
                    scenario_id=draw.scenario_id,
                    weight=weight,
                    uncovered_minutes=sum(losses),
                    gain_minutes=sum(paired),
                )
            )
        units = tuple(
            UnitImpact(
                unit_id=u.unit_id,
                reference_beds=u.reference_beds,
                expected_uncovered_minutes=fsum(means[i]),
                expected_gain_minutes=gain[i],
                uncovered_minutes_per_origin_bed=fsum(means[i]) / u.reference_beds
                if u.reference_beds
                else None,
                probability_worse=unit_worse[i],
                hourly_uncovered_minutes=tuple(means[i]),
                reference_staff=u.reference_staff,
                hourly_staff_change={k: tuple(v) for k, v in staff_change[i].items()},
                hourly_staff_change_per_origin_staff={
                    k: tuple(n / u.reference_staff[k] for n in v)
                    if u.reference_staff.get(k)
                    else None
                    for k, v in staff_change[i].items()
                },
            )
            for i, u in enumerate(origin.units)
        )
        impacts.append(
            PlanImpact(
                plan_id=plan.plan_id,
                admissible=not worsens_floor and not missing_floors,
                missing_donor_floors=tuple(sorted(missing_floors)),
                expected_uncovered_minutes=fsum(o.weight * o.uncovered_minutes for o in outcomes),
                expected_gain_minutes=fsum(o.weight * o.gain_minutes for o in outcomes),
                probability_worse=fsum(o.weight for o in outcomes if o.gain_minutes < 0),
                additional_floor_breach_probability=floor_risk,
                units=units,
                scenarios=tuple(outcomes),
            )
        )
    return NetworkAssessment(
        as_of=origin.as_of, selected_plan_id=select_staffing_plan(impacts), plans=tuple(impacts)
    )


def select_staffing_plan(impacts: Sequence[PlanImpact]) -> str:
    return min(
        (p for p in impacts if p.admissible),
        key=lambda p: (p.expected_uncovered_minutes, p.plan_id != "no_op", p.plan_id),
    ).plan_id
