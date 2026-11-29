"""Independent native-origin and asynchronous history boundaries for paired staffing draws."""

from datetime import UTC, datetime, timedelta

import pytest

from hospitalos.decision_support.contracts import (
    CareTask,
    Distribution,
    PublicSnapshot,
    ReinforcementOption,
    StaffShift,
    StayState,
)
from hospitalos.operational.commitments import CommitmentRevision, replay_commitments
from hospitalos.operational.event_forecasts import EventRecord
from hospitalos.operational.joint_history import StaffingOptions, joint_assessment, workload_context

T = datetime(2026, 11, 28, 10, tzinfo=UTC)
H = timedelta(hours=1)
D = timedelta(days=1)


def setup(hours=1):
    units = ("donor", "ward")
    snapshots = tuple(
        PublicSnapshot(
            snapshot_id=u,
            fingerprint=u,
            as_of=T,
            unit={"unit_id": u, "profile_id": "adult", "profile_version": "1"},
            beds=(),
            stays=(),
            admissions=(),
            reinforcements=(),
            teams=(),
            roster_coverage=[{"skill": s, "start": T, "end": T + hours * H} for s in ("IDE", "AS")],
            shifts=[
                StaffShift(
                    staff_id="float", skill="IDE", start=T, end=T + hours * H, status="scheduled"
                )
            ]
            if u == "donor"
            else (),
        )
        for u in units
    )
    options = StaffingOptions(
        origin={
            "as_of": T,
            "hours": hours,
            "units": [
                {"unit_id": u, "reference_beds": 0, "minimum_staff": {"IDE": [0] * hours}}
                for u in units
            ],
            "mobiles": [
                {
                    "resource_id": "float",
                    "skill": "IDE",
                    "home_unit": "donor",
                    "eligible_units": ["ward"],
                    "start_hour": 0,
                    "end_hour": hours,
                }
            ],
        },
        travel_hours={"float": 0},
        plans=[
            {
                "plan_id": "lend",
                "moves": [
                    {
                        "resource_id": "float",
                        "from_unit": "donor",
                        "to_unit": "ward",
                        "start_hour": 0,
                        "end_hour": hours,
                    }
                ],
            }
        ],
    )
    return options, snapshots, replay_commitments([], "site", T)


def row(day, hour, uid, target, ctx, value):
    start = T - day * D + hour * H
    return EventRecord(
        sample_id=f"{day}-{hour}-{uid}-{target}-{ctx}",
        hospital_id="site",
        unit_id=uid,
        target=target,
        context=ctx,
        start=start,
        end=start + H,
        available_at=start + H,
        context_available_at=T - day * D,
        value=value,
    )


def block(day=1, hours=1):
    _, wards, _ = setup(hours)
    contexts = {(s.unit.unit_id, k): workload_context(s, k) for s in wards for k in ("IDE", "AS")}
    return [
        r
        for h in range(hours)
        for r in [
            row(day, h, "donor", "workload", contexts["donor", "IDE"], 0),
            row(day, h, "ward", "workload", contexts["ward", "IDE"], 60),
            row(day, h, "donor", "workload", contexts["donor", "AS"], 0),
            row(day, h, "ward", "workload", contexts["ward", "AS"], 20),
            row(day, h, "donor", "reinforcement", "float", 1),
        ]
    ]


def edit(record, **fields):
    return EventRecord.model_validate({**record.model_dump(), **fields})


def test_replay_time_revisions_withdrawals_and_unrelated_duplicates():
    args = setup()
    rows = block()
    original = rows[1]
    changed = edit(original, revision=2, value=120)
    late = edit(original, revision=3, value=1000, available_at=T + H)
    other1 = row(1, 0, "donor", "reinforcement", "other", 0)
    other2 = edit(other1, sample_id="other-two")
    result = joint_assessment(*args, rows + [original, changed, late, other1, other2], 1)
    assert result.historical_blocks == 1
    base, plan = result.assessment.plans
    assert (base.expected_uncovered_minutes, plan.expected_uncovered_minutes) == (140, 80)
    assert plan.units[0].reference_staff == {"AS": 0, "IDE": 1}
    assert plan.units[1].reference_staff == {"AS": 0, "IDE": 0}
    for correction in (
        edit(original, revision=2, withdrawn=True, value=None),
        edit(original, revision=2, context="other"),
    ):
        assert joint_assessment(*args, rows + [correction], 1).assessment is None
    duplicate = edit(rows[-1], sample_id="duplicate-attendance")
    partial = joint_assessment(*args, rows + [duplicate] + block(2), 1)
    assert partial.historical_blocks == 1 and partial.assessment
    assert "ambiguous_hourly_measurements" in partial.reasons


def test_requires_full_context_at_historical_origin_and_whole_minutes():
    args = setup(2)
    rows = block(hours=2)
    rows[-1] = edit(rows[-1], context_available_at=T - D + H)
    out = joint_assessment(*args, rows, 1)
    assert "context_unavailable_at_historical_origin" in out.reasons
    assert out.historical_blocks == 0
    rows = block(hours=2)
    rows[0] = edit(rows[0], value=0.5)
    assert "fractional_staff_minutes_unsupported" in joint_assessment(*args, rows, 1).reasons


def test_validates_reference_staff_and_partial_or_duplicate_person_slots():
    options, (a, b), ledger = setup()
    scopes = (
        options.origin.units[0].model_copy(update={"reference_staff": {"IDE": 9}}),
        options.origin.units[1],
    )
    false_reference = options.model_copy(
        update={"origin": options.origin.model_copy(update={"units": scopes})}
    )
    assert (
        "reference_staff_differs_from_origin_roster:donor"
        in joint_assessment(false_reference, (a, b), ledger, block(), 1).reasons
    )
    partial = a.shifts[0].model_copy(update={"start": T + timedelta(minutes=20)})
    result = joint_assessment(
        options, (a.model_copy(update={"shifts": (partial,)}), b), ledger, block(), 1
    )
    assert not result.assessment and "subhour_shift:donor:float" in result.reasons
    result = joint_assessment(
        options, (a, b.model_copy(update={"shifts": a.shifts})), ledger, block(), 1
    )
    assert not result.assessment and "overlapping_person:float" in result.reasons


@pytest.mark.parametrize(
    "scheduled,minimum,problem",
    [
        (1, 1, "native_lender_floor_understated"),
        (0, 0, "native_lender_spare_exceeded"),
        (None, 0, "native_lender_commitment_unknown"),
    ],
)
def test_native_donor_limits_are_never_loosened_by_scenario_or_envelope(
    scheduled, minimum, problem
):
    options, (a, b), ledger = setup()
    offer = ReinforcementOption(
        option_id="R",
        skill="IDE",
        start=T,
        end=T + H,
        source="shared_unit",
        confirmation="requested",
        lending_unit="donor",
        lending_unit_scheduled=scheduled,
        lending_unit_minimum=minimum,
    )
    out = joint_assessment(
        options, (a, b.model_copy(update={"reinforcements": (offer,)})), ledger, block(), 1
    )
    assert out.assessment.selected_plan_id == "no_op"
    plan = out.assessment.plans[1]
    assert not plan.admissible and plan.expected_gain_minutes == 60
    assert plan.native_lending_violations == (f"{problem}:donor:IDE:0",)


def stay(task_staff=1, minutes=20):
    return StayState(
        stay_id="s",
        bed_id=None,
        medical_authorization="not_authorized",
        destination="home",
        transport_need="none",
        care=[{"skill": "IDE", "day_minutes_per_hour": minutes, "night_minutes_per_hour": minutes}],
        tasks=[
            CareTask(
                task_id="t",
                skill="IDE",
                start=T,
                minutes=15,
                staff_required=task_staff,
                status="known",
            )
        ],
        provenance={},
    )


def test_current_load_is_a_historical_origin_covariate_and_missing_provenance_abstains():
    options, (a, b), ledger = setup(hours=2)
    b = b.model_copy(update={"stays": (stay(),)})
    rows = block(hours=2)
    assert (
        "conditioned_workload_history_required:ward:IDE"
        in joint_assessment(options, (a, b), ledger, rows, 1).reasons
    )
    rows = [
        edit(r, context=workload_context(b, r.context.split(":", 1)[0]))
        if r.unit_id == "ward"
        else r
        for r in rows
    ]
    result = joint_assessment(options, (a, b), ledger, rows, 1)
    assert result.assessment.selected_plan_id == "lend"
    newer = b.model_copy(update={"stays": (stay(minutes=22),)})
    assert not joint_assessment(options, (a, newer), ledger, rows, 1).assessment
    ctx_rows = [edit(r, context_available_at=r.start) if r.unit_id == "ward" else r for r in rows]
    assert (
        "context_unavailable_at_historical_origin"
        in joint_assessment(options, (a, b), ledger, ctx_rows, 1).reasons
    )
    multistaff = b.model_copy(update={"stays": (stay(task_staff=2),)})
    assert (
        "simultaneous_task_not_identified_in_aggregate:ward:IDE"
        in joint_assessment(options, (a, multistaff), ledger, rows, 1).reasons
    )


def test_known_commitment_status_and_identity_condition_attendance():
    options, snaps, _ = setup()
    fields = {
        "hospital_id": "site",
        "commitment_id": "order",
        "effect_id": "e",
        "source": "staffing",
        "version": 1,
        "event_at": T,
        "available_at": T,
        "requested_at": T,
        "kind": "reinforcement",
        "unit_id": "donor",
        "resource_id": "float",
        "skill": "IDE",
        "status": "confirmed",
        "confirmed": 1,
        "realized": 0,
        "effective_from": T,
        "effective_until": T + H,
    }
    rows = block()
    for status, addition in (
        ("confirmed", {}),
        ("present", {"staff_ids": ["float"], "realized": 1, "effect_state": "active"}),
    ):
        ledger = replay_commitments([CommitmentRevision(**{**fields, **addition})], "site", T)
        assert not joint_assessment(options, snaps, ledger, rows, 1).assessment
        known = edit(rows[-1], context=f"float:{status}")
        # Origin presence does not imply a full future hour of presence.
        assert (
            joint_assessment(
                options, snaps, ledger, [*rows[:-1], known], 1
            ).assessment.selected_plan_id
            == "lend"
        )
        absent = edit(known, value=0)
        assert (
            joint_assessment(
                options, snaps, ledger, [*rows[:-1], absent], 1
            ).assessment.selected_plan_id
            == "no_op"
        )
    for overrides, reason in [
        ({"effective_from": T + timedelta(minutes=5)}, "subhour_reinforcement:order"),
        ({"requested": 2}, "unidentified_reinforcement:order"),
        ({"realized": 1}, "present_staff_identities_missing:order"),
        ({"source_unit_id": "ward"}, "inherited_loan_itinerary_unrepresented:order"),
    ]:
        ledger = replay_commitments([CommitmentRevision(**{**fields, **overrides})], "site", T)
        result = joint_assessment(options, snaps, ledger, rows, 1)
        assert not result.assessment and reason in result.reasons


def test_wrong_snapshot_cutoff_rejected_even_if_ledger_matches():
    options, (a, b), ledger = setup()
    with pytest.raises(ValueError, match="origin"):
        joint_assessment(options, (a, b.model_copy(update={"as_of": T - H})), ledger, block(), 1)


def test_context_preserves_delay_probability_pairs_and_physical_empty_ward_scale():
    _, (a, _), _ = setup()
    heavier = a.model_copy(update={"unit": a.unit.model_copy(update={"profile_version": "2"})})
    assert workload_context(a, "IDE") != workload_context(heavier, "IDE")
    care = stay()
    early = care.model_copy(update={"ready_delay": Distribution(support=(0, 12), weights=(9, 1))})
    late = care.model_copy(update={"ready_delay": Distribution(support=(0, 12), weights=(1, 9))})
    assert workload_context(a.model_copy(update={"stays": (early,)}), "IDE") != workload_context(
        a.model_copy(update={"stays": (late,)}), "IDE"
    )


def test_return_trip_reserves_native_donor_capacity_after_the_assignment():
    options, (a, b), ledger = setup(hours=3)
    plan = options.plans[0]
    shortened = plan.moves[0].model_copy(update={"end_hour": 2})
    options = options.model_copy(
        update={
            "plans": (plan.model_copy(update={"moves": (shortened,)}),),
            "travel_hours": {"float": 1},
        }
    )
    cap = ReinforcementOption(
        option_id="limit",
        skill="IDE",
        start=T + 2 * H,
        end=T + 3 * H,
        source="shared_unit",
        confirmation="requested",
        lending_unit="donor",
        lending_unit_minimum=0,
        lending_unit_scheduled=0,
    )
    out = joint_assessment(
        options, (a, b.model_copy(update={"reinforcements": (cap,)})), ledger, block(hours=3), 1
    )
    assert out.assessment.selected_plan_id == "no_op"
    impact = out.assessment.plans[1]
    assert impact.expected_gain_minutes == 60
    assert impact.native_lending_violations == ("native_lender_spare_exceeded:donor:IDE:2",)
