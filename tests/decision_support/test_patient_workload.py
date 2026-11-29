"""Composed ward demand: known care, waiting costs, disjoint measurements and travel."""

from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import ValidationError

from hospitalos.decision_support.candidates import make_plan
from hospitalos.decision_support.contracts import (
    AdmissionRequest,
    BedState,
    Distribution,
    TeamCapacity,
)
from hospitalos.decision_support.reference_forecaster import ForecastConfig, ReferenceForecaster
from hospitalos.decision_support.snapshot import load_profile
from hospitalos.hybrid.models import State
from hospitalos.hybrid.scenarios import FutureAssumptions
from hospitalos.operational.admission_guard import AdmissionGuard
from hospitalos.operational.cleaning_bridge import CleaningBinding
from hospitalos.operational.commitments import CommitmentRevision, replay_commitments
from hospitalos.operational.event_forecasts import EventForecastModel, EventRecord
from hospitalos.operational.joint_history import background_workload_context, joint_assessment

from .test_joint_history import D, H, T, edit, row, setup

HOURS = 4


def case(support=(1,), *, waiting=True, compatible=True):
    options, (donor, ward), old = setup(HOURS)
    prov = {"source": "cleaners", "obs_id": "effect", "event_time": T, "available_at": T}
    residual = Distribution(support=support, weights=(1,) * len(support))
    bed = BedState(bed_id="bed-1", status="cleaning", cleaning=residual, provenance=prov)
    req = AdmissionRequest(
        request_id="arrival",
        requirements=() if compatible else ("isolation",),
        expected_arrival=T,
        arrival_delay=Distribution.point(0),
        care=[
            {"skill": k, "day_minutes_per_hour": m, "night_minutes_per_hour": m}
            for k, m in (("IDE", 120), ("AS", 0))
        ],
        admission_task_minutes=12,
        provenance=prov,
    )
    ward = ward.model_copy(update={"beds": (bed,), "admissions": (req,) if waiting else ()})
    units = (
        options.origin.units[0],
        options.origin.units[1].model_copy(update={"reference_beds": 1}),
    )
    options = options.model_copy(
        update={
            "origin": options.origin.model_copy(update={"units": units}),
            "workload_mode": "h24_plus_background",
        }
    )
    start = T - timedelta(minutes=45)
    cleaning = CommitmentRevision(
        hospital_id=old.hospital_id,
        commitment_id="clean",
        effect_id="effect",
        version=1,
        source="cleaners",
        event_at=T,
        available_at=T,
        requested_at=start,
        kind="cleaning",
        unit_id="ward",
        resource_id="bed-1",
        status="in_progress",
        effect_state="active",
        effective_from=start,
        started_at=start,
        confirmed=1,
    )
    ledger = replay_commitments([cleaning], old.hospital_id, T)
    binding = CleaningBinding(
        unit_id="ward",
        bed_id="bed-1",
        commitment_id="clean",
        effect_id="effect",
        started_at=start,
        estimated_end=None,
        source="native_residual",
        reason="",
        native_hours=residual,
    )
    return options, (donor, ward), ledger, binding


def records(wards, days=(1, 2)):
    rows = []
    for day in days:
        cut = T - day * D
        for h in range(HOURS):
            for w in wards:
                uid = w.unit.unit_id
                for sk in ("IDE", "AS"):
                    ctx = background_workload_context(w, sk)
                    value = 30 if (uid, sk) == ("donor", "IDE") else 0
                    measurement = row(day, h, uid, "workload", ctx, value)
                    rows.append(
                        edit(measurement, target="background_workload", background_origin=cut)
                    )
            rows.append(row(day, h, "donor", "reinforcement", "float", 1))
    return rows


def guard_for(args):
    _, wards, ledger, _ = args
    return AdmissionGuard(
        state=State.model_validate(
            {
                "at": T,
                "hospital_id": ledger.hospital_id,
                "fingerprint": "s",
                "units": [
                    {"id": u, "staffed_beds": 1, "cleaning_teams": 1} for u in ("donor", "ward")
                ],
                "beds": [{"id": "bed-1", "unit_id": "ward", "state": "dirty"}],
                "patients": [
                    {
                        "id": a.request_id,
                        "status": "waiting",
                        "waiting_since": T,
                        "compatible_units": ["ward"],
                        "requirements": a.requirements,
                    }
                    for a in wards[1].admissions
                ],
            }
        )
    )


def assess(args, history, guard=None):
    opts, wards, ledger, binding = args
    return joint_assessment(
        opts,
        wards,
        ledger,
        history,
        2,
        cleaning_bindings=(binding,),
        admission_guard=guard if guard is not None else guard_for(args),
    )


@pytest.mark.parametrize(
    "hours, waiting, compatible, chosen, arrival_hour, gain, baseline",
    [
        (1, True, True, "lend", 1, 60, 492),
        (3, True, True, "no_op", 3, -60, 492),
        (1, False, True, "no_op", None, -120, 0),
        (3, False, True, "no_op", None, -120, 0),
        (1, True, False, "no_op", None, -120, 492),
    ],
)
def test_cleaning_changes_the_decision_only_through_an_admitted_patient(
    hours,
    waiting,
    compatible,
    chosen,
    arrival_hour,
    gain,
    baseline,
):
    args = case((hours,), waiting=waiting, compatible=compatible)
    res = assess(args, records(args[1]))
    assert res.context == "h24_origin_cohort_plus_background_and_attendance"
    assert res.assessment.selected_plan_id == chosen
    ref, lend = res.assessment.plans
    assert (ref.expected_uncovered_minutes, lend.expected_gain_minutes) == (baseline, gain)
    trace = next(w for w in res.patient_workload if w.unit_id == "ward")
    assert trace.expected_admissions == tuple(float(h == arrival_hour) for h in range(HOURS))
    assert trace.expected_in_unit_minutes["IDE"] == tuple(
        120 * (arrival_hour is not None and h >= arrival_hour) + 12 * (h == arrival_hour)
        for h in range(HOURS)
    )
    # Waiting care is inaccessible to the mobile, including an unperformed admission act.
    assert sum(trace.expected_uncovered_waiting_minutes) == (
        120 * arrival_hour if arrival_hour is not None else (492 if waiting else 0)
    )


def test_joint_native_draws_are_paired_and_total_workload_never_fills_missing_background():
    args = case((1, 3))
    rows = records(args[1])
    output = assess(args, rows)
    assert output.historical_blocks == 2
    base, loan = output.assessment.plans
    assert len(base.scenarios) == 8 and len(loan.scenarios) == 8
    assert [d.scenario_id for d in base.scenarios] == [d.scenario_id for d in loan.scenarios]
    assert all(d.weight == 1 / 8 for d in loan.scenarios)
    assert {d.gain_minutes for d in loan.scenarios} <= {60, -60}
    total = edit(rows[0], target="workload", background_origin=None, value=999)
    later = edit(rows[0], revision=2, value=300, available_at=T + H)
    # The hourly all-patient observable has its own target, distinct even under the same stratum.
    assert assess(args, [*rows, total, later]) == output
    another_origin = edit(
        rows[1],
        sample_id="another",
        background_origin=rows[1].background_origin - H,
        context_available_at=rows[1].background_origin - H,
        value=900,
    )
    assert assess(args, [*rows, another_origin]) == output
    assert assess(args, [*rows[1:], total]).assessment is None
    assert joint_assessment(*args[:3], rows, 2).assessment is None


def test_background_labels_cannot_be_queried_as_total_and_require_a_known_cohort():
    args = case()
    rows = records(args[1])
    label = rows[0]
    model = EventForecastModel.fit(rows, as_of=T)
    law = model.predict(
        "workload",
        label.unit_id,
        hospital_id=label.hospital_id,
        as_of=T,
        context=label.context,
        context_available_at=T,
    )
    assert law.status == "unavailable"
    with pytest.raises(ValueError, match="Unknown forecast target"):
        model.predict("background_workload", label.unit_id, as_of=T)
    for fields in (
        {"background_origin": None},
        {"background_origin": T + H},
        {"context_available_at": label.background_origin + timedelta(minutes=1)},
    ):
        with pytest.raises(ValidationError):
            EventRecord.model_validate({**label.model_dump(), **fields})


@pytest.mark.parametrize(
    "reason, changes, arrivals",
    [
        (
            "staffed_bed_limit_at_admission",
            [
                {
                    "kind": "resource_change",
                    "resource": "staffed_beds",
                    "id": "cap",
                    "target_id": "ward",
                    "minute": 60,
                    "capacity": 0,
                }
            ],
            [],
        ),
        (
            "admission_gate_closed",
            [
                {
                    "kind": "bed_admissions",
                    "id": "close",
                    "bed_id": "bed-1",
                    "minute": 60,
                    "admissions_open": False,
                }
            ],
            [],
        ),
        (
            None,
            [
                {
                    "kind": "bed_admissions",
                    "id": "close",
                    "bed_id": "bed-1",
                    "minute": 61,
                    "admissions_open": False,
                }
            ],
            [],
        ),
        (
            "external_arrival_not_in_h24",
            [],
            [
                {
                    "id": "future",
                    "compatible_units": ["ward"],
                    "minute_options": [45],
                    "count_options": [0, 1],
                }
            ],
        ),
        (
            None,
            [],
            [
                {
                    "id": "future",
                    "compatible_units": ["ward"],
                    "minute_options": [240],
                    "count_options": [1],
                }
            ],
        ),
    ],
)
def test_admissions_honor_the_shared_capacity_calendar_without_evicting_occupants(
    reason, changes, arrivals
):
    args = case()
    guard = replace(
        guard_for(args),
        future=FutureAssumptions.model_validate(
            {"declared_at": T, "changes": changes, "arrivals": arrivals}
        ),
    )
    result = assess(args, records(args[1]), guard)
    if reason:
        assert result.assessment is None
        assert any(r.startswith(reason) for r in result.reasons)
    else:
        assert result.assessment is not None


def test_priority_and_new_cleaning_capacity_are_checked_against_minute_engine():
    args = case()
    _, wards, _, _ = args
    ward = wards[1]
    first = ward.admissions[0]
    urgent = first.model_copy(update={"request_id": "urgent"})
    ward = ward.model_copy(update={"admissions": (first, urgent)})
    guard = guard_for(args)
    p = guard.state.patients[0]
    priority = replace(
        guard,
        state=guard.state.model_copy(
            update={"patients": (p, p.model_copy(update={"id": "urgent", "priority": 5}))}
        ),
    )
    config = ForecastConfig(load_profile(), None, (101,), T, HOURS)

    def trajectories(s):
        return ReferenceForecaster().runs(s, make_plan(s, "auto", (), "reference"), config)

    assert any("waiting_priority_conflict" in r for r in priority.reasons(ward, trajectories(ward)))
    no_team = replace(
        guard,
        state=guard.state.model_copy(
            update={
                "units": tuple(
                    u.model_copy(update={"cleaning_teams": 0}) for u in guard.state.units
                )
            }
        ),
    )
    # An observed ongoing job persists even when current residual capacity is zero.
    assert not no_team.reasons(wards[1], trajectories(wards[1]))
    bed = wards[1].beds[0].model_copy(update={"status": "dirty"})
    dirty = wards[1].model_copy(
        update={
            "beds": (bed,),
            "teams": (
                TeamCapacity(
                    team="cleaning", start=T, end=T + HOURS * H, capacity=1, external_commitments=0
                ),
            ),
        }
    )
    assert any(
        "cleaning_team_limit_at_start" in r for r in no_team.reasons(dirty, trajectories(dirty))
    )


@pytest.mark.parametrize(
    "documents,transport,expected",
    [
        (False, False, "departure_blocked:ward:occupant:documents_not_confirmed"),
        (True, True, "departure_resource_timeline_not_replayed:ward:occupant"),
        (True, False, None),
    ],
)
def test_departure_before_bed_reuse_requires_matched_public_logistics(
    documents, transport, expected
):
    args = case(waiting=False)
    snap = args[1][1]
    guard = guard_for(args)
    state = guard.state.model_dump()
    state["beds"][0].update(state="occupied", occupant="occupant")
    state["patients"] = [
        {
            "id": "occupant",
            "bed_id": "bed-1",
            "status": "admitted",
            "medically_cleared": True,
            "compatible_units": ["ward"],
            "waiting_since": T,
        }
    ]
    state["discharges"] = [
        {
            "id": "occupant",
            "documents_ready": documents,
            "escort_required": False,
            "transport_required": transport,
            "transport_requested": transport,
            "transport_pool_id": "vans" if transport else None,
            "downstream_required": False,
        }
    ]
    if transport:
        state["pools"] = [
            {"id": "vans", "resource": "transport", "unit_ids": ["ward"], "available": 1}
        ]
    guard = replace(guard, state=State.model_validate(state))
    run = ReferenceForecaster().runs(
        snap,
        make_plan(snap, "auto", (), "reference"),
        ForecastConfig(load_profile(), None, (101,), T, HOURS),
    )[0]
    # Probe the guard independently with a proposed native departure.
    reasons = guard.reasons(snap, [replace(run, departures={"occupant": 1})])
    if expected:
        assert reasons == (expected,)
    else:
        assert not reasons
