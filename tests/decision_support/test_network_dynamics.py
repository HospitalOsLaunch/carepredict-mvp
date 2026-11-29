"""Paired network trajectories, conservation, physical coverage and frozen scale."""

from datetime import UTC, datetime

import pytest

from hospitalos.operational.network_dynamics import (
    CoverageCell,
    MobileRealization,
    MobileRoster,
    NetworkOrigin,
    NetworkScenario,
    Redeployment,
    StaffingPlan,
    UnitScope,
    assess_network,
)

AT = datetime(2026, 11, 28, 10, tzinfo=UTC)
UNITS = ("A", "B", "C")


def origin(hours=1, people=("m",), minimum=0):
    units = [
        UnitScope(
            unit_id=u,
            reference_beds=beds,
            reference_staff={"IDE": 4},
            minimum_staff={"IDE": (minimum,) * hours} if u == "A" and minimum is not None else {},
        )
        for u, beds in zip(UNITS, (0, 2, 40), strict=True)
    ]
    mobiles = [
        MobileRoster(
            resource_id=m,
            skill="IDE",
            home_unit="A",
            eligible_units=("B", "C"),
            start_hour=0,
            end_hour=hours,
        )
        for m in people
    ]
    return NetworkOrigin(as_of=AT, hours=hours, units=units, mobiles=mobiles)


def draw(network, name, weight, demand, stationary, *, presence_mask=None, travel=0):
    cells = [
        CoverageCell(unit_id=u, skill="IDE", hour=h, base_minutes=minutes, stationary_staff=n)
        for u, minutes, n in zip(UNITS, demand, stationary, strict=True)
        for h in range(network.hours)
    ]
    presence = (True,) * network.hours if presence_mask is None else presence_mask
    return NetworkScenario(
        scenario_id=name,
        weight=weight,
        cells=cells,
        mobile_states=[
            MobileRealization(
                resource_id=m.resource_id, present_hours=presence, travel_hours=travel
            )
            for m in network.mobiles
        ],
    )


def move(resource="m", to="B", start=0, end=1):
    return Redeployment(
        resource_id=resource, from_unit="A", to_unit=to, start_hour=start, end_hour=end
    )


def test_three_competing_units_are_scored_on_the_same_futures():
    n = origin()
    draws = [
        draw(n, "busyB", 6, (60, 120, 0), (1, 0, 0)),
        draw(n, "busyC", 4, (120, 0, 120), (1, 0, 0)),
    ]
    plans = [StaffingPlan(plan_id=u, moves=(move(to=u),)) for u in ("B", "C")]
    out = assess_network(n, draws, plans)
    base, b, c = out.plans
    assert out.selected_plan_id == "B"
    assert [p.expected_uncovered_minutes for p in (base, b, c)] == pytest.approx([120, 108, 120])
    assert b.expected_gain_minutes == pytest.approx(12)
    assert b.probability_worse == pytest.approx(0.4)
    assert [s.gain_minutes for s in b.scenarios] == [60, -60]
    a, receiver, third = b.units
    assert [u.expected_gain_minutes for u in b.units] == pytest.approx([-24, 36, 0])
    assert a.probability_worse == pytest.approx(0.4)
    assert receiver.uncovered_minutes_per_origin_bed == pytest.approx(36 / 2)
    assert a.uncovered_minutes_per_origin_bed is None
    assert third.hourly_staff_change["IDE"] == (0,)
    assert receiver.hourly_staff_change["IDE"] == (1,)
    assert a.hourly_staff_change_per_origin_staff["IDE"] == (-0.25,)
    assert sum(u.expected_uncovered_minutes for u in b.units) == pytest.approx(
        b.expected_uncovered_minutes
    )
    # A policy must choose before seeing the realized future; it cannot claim the oracle's 84 min.
    assert out.plans[1].expected_uncovered_minutes > 0.6 * 60 + 0.4 * 120


def test_unknown_minimum_abstains_and_cumulative_donor_floor_is_enforced():
    plan = StaffingPlan(plan_id="both", moves=(move("m1", "B"), move("m2", "C")))
    one = StaffingPlan(plan_id="one", moves=(move("m1", "B"),))
    n = origin(people=("m1", "m2"), minimum=2)
    s = draw(n, "d", 1, (0, 120, 120), (1, 0, 0))
    result = assess_network(n, [s], [one, plan])
    assert result.selected_plan_id == "one"
    assert result.plans[1].admissible and not result.plans[2].admissible
    assert result.plans[2].additional_floor_breach_probability == 1
    assert result.plans[2].expected_gain_minutes == 120
    unknown = origin(people=("m1", "m2"), minimum=None)
    issue = assess_network(unknown, [s], [one])
    assert issue.selected_plan_id == "no_op"
    assert issue.plans[1].missing_donor_floors == (("A", "IDE"),)
    assert not issue.plans[1].admissible
    zero = assess_network(origin(people=("m1", "m2"), minimum=0), [s], [plan])
    assert zero.selected_plan_id == "both"


def test_no_double_booking_travel_return_and_unrealized_staff():
    n = origin(hours=6)
    s = draw(
        n,
        "d",
        1,
        (60, 60, 60),
        (0, 0, 0),
        presence_mask=(True, False, True, True, True, True),
        travel=1,
    )
    p = StaffingPlan(plan_id="B", moves=(move(end=4),))
    base, cand = assess_network(n, [s], [p]).plans
    # Outbound hour 0, absent hour 1, re-entry home and outbound hour 2,
    # active in B at hour 3, return in hour 4, active at home at hour 5.
    assert base.units[0].hourly_uncovered_minutes == (0, 60, 0, 0, 0, 0)
    assert cand.units[1].hourly_uncovered_minutes == (60, 60, 60, 0, 60, 60)
    assert cand.units[0].hourly_uncovered_minutes == (60, 60, 60, 60, 60, 0)
    with pytest.raises(ValueError, match="Overlapping"):
        assess_network(
            n,
            [s],
            [StaffingPlan(plan_id="overlap", moves=(move(end=3), move(to="C", start=2, end=6)))],
        )
    with pytest.raises(ValueError, match="outside"):
        assess_network(n, [s], [StaffingPlan(plan_id="long", moves=(move(end=7),))])


def test_paired_reference_for_assignments_that_never_materialize():
    n = origin(minimum=4)
    s = draw(n, "closed", 1, (60, 60, 60), (1, 0, 0), presence_mask=(False,))
    base, loan = assess_network(n, [s], [StaffingPlan(plan_id="loan", moves=(move(),))]).plans
    assert base.expected_uncovered_minutes == loan.expected_uncovered_minutes == 120
    assert loan.additional_floor_breach_probability == 0
    assert loan.admissible
    assert base.plan_id == "no_op"


def test_native_simultaneity_and_skills_share_no_people():
    n = origin()
    s = draw(n, "work", 1, (0, 0, 0), (0, 1, 0))
    cells = [c.model_copy(update={"tasks": ((20, 2),)}) if c.unit_id == "B" else c for c in s.cells]
    cells.extend(
        CoverageCell(unit_id=u, skill="AS", hour=0, base_minutes=60, stationary_staff=0)
        for u in UNITS
    )
    s = s.model_copy(update={"cells": tuple(cells)})
    base, loan = assess_network(n, [s], [StaffingPlan(plan_id="B", moves=(move(),))]).plans
    assert base.expected_uncovered_minutes == 220
    assert loan.expected_uncovered_minutes == 180
    assert all(unit.hourly_staff_change["AS"] == (0,) for unit in loan.units)
    assert loan.units[1].hourly_staff_change_per_origin_staff["AS"] is None


def test_missing_or_duplicate_cells_and_attendance_are_rejected():
    n = origin()
    s = draw(n, "test", 1, (0, 0, 0), (1, 0, 0))
    for cells in [s.cells[1:], s.cells + (s.cells[0],)]:
        with pytest.raises(ValueError, match="one observation"):
            assess_network(n, [s.model_copy(update={"cells": cells})], [])
    with pytest.raises(ValueError, match="attendance vector"):
        assess_network(n, [s.model_copy(update={"mobile_states": ()})], [])
    with pytest.raises(ValueError, match="scenario"):
        assess_network(n, [s, s], [])
    with pytest.raises(ValueError, match="reserved"):
        assess_network(n, [s], [StaffingPlan(plan_id="no_op")])


def test_absolute_and_relative_outputs_across_sizes():
    single = origin()
    double_raw = origin(people=("m1", "m2"))
    double = double_raw.model_copy(
        update={
            "units": tuple(
                u.model_copy(
                    update={"reference_beds": 2 * u.reference_beds, "reference_staff": {"IDE": 8}}
                )
                for u in double_raw.units
            )
        }
    )
    small_draw = draw(single, "small", 1, (60, 120, 0), (1, 0, 0))
    large_draw = draw(double, "large", 1, (120, 240, 0), (2, 0, 0))
    small = assess_network(single, [small_draw], [StaffingPlan(plan_id="B", moves=(move(),))])
    large = assess_network(
        double, [large_draw], [StaffingPlan(plan_id="B", moves=(move("m1"), move("m2")))]
    )
    smaller, bigger = small.plans[1], large.plans[1]
    assert large.selected_plan_id == small.selected_plan_id == "B"
    assert bigger.expected_gain_minutes == 2 * smaller.expected_gain_minutes
    assert (
        bigger.units[1].uncovered_minutes_per_origin_bed
        == smaller.units[1].uncovered_minutes_per_origin_bed
    )
    assert (
        bigger.units[1].hourly_staff_change_per_origin_staff
        == smaller.units[1].hourly_staff_change_per_origin_staff
    )


def test_equal_staff_hours_can_produce_different_coverage():
    n = origin(hours=8, people=("m1", "m2"))
    s = draw(n, "surge", 1, (0, 0, 0), (0, 0, 0))
    s = s.model_copy(
        update={
            "cells": tuple(
                c.model_copy(update={"base_minutes": 120}) if c.unit_id == "B" and c.hour < 4 else c
                for c in s.cells
            )
        }
    )
    front = StaffingPlan(plan_id="front", moves=(move("m1", end=4), move("m2", end=4)))
    long = StaffingPlan(plan_id="long", moves=(move("m1", end=8),))
    out = assess_network(n, [s], [front, long])
    _, front_score, long_score = out.plans
    assert out.selected_plan_id == "front"
    assert (
        sum(front_score.units[1].hourly_staff_change["IDE"])
        == sum(long_score.units[1].hourly_staff_change["IDE"])
        == 8
    )
    assert front_score.expected_uncovered_minutes == 0
    assert long_score.expected_uncovered_minutes == 240
