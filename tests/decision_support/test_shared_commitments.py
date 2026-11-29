from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest
from pydantic import ValidationError

from hospitalos.decision_support.candidates import make_plan
from hospitalos.decision_support.reference_forecaster import ForecastConfig, ReferenceForecaster
from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.hybrid.demo import pathway_request
from hospitalos.hybrid.models import Action, Bed, Unit
from hospitalos.hybrid.scenarios import FutureTape
from hospitalos.hybrid.scoring import score
from hospitalos.hybrid.simulation import simulate
from hospitalos.operational.commitments import (
    CommitmentRevision,
    CommitmentState,
    project_network_commitments,
    replay_commitments,
)

T = datetime(2026, 10, 24, 8, tzinfo=UTC)
H = timedelta(hours=1)
U = "medicine"
HID = "fictional-hospital"


def report(**values):
    base = {
        "hospital_id": HID,
        "commitment_id": "request",
        "effect_id": "allocation",
        "version": 1,
        "source": "roster",
        "event_at": T,
        "available_at": T,
        "requested_at": T - H,
        "kind": "reinforcement",
        "unit_id": U,
        "resource_id": "mobile",
        "status": "confirmed",
        "effective_from": T,
        "effective_until": T + 4 * H,
        "requested": 2,
        "confirmed": 1,
        "realized": 0,
        "skill": "IDE",
    }
    return CommitmentRevision(**(base | values))


def state(*rows, at=T):
    return replay_commitments(rows, HID, at)


def inputs(at=T):
    hybrid = pathway_request().state().model_copy(update={"at": at})
    hybrid = hybrid.model_copy(
        update={
            "beds": (
                *hybrid.beds,
                Bed(id="extra", unit_id=U, state="clean", capabilities=("oxygen",)),
                Bed(id="dirty", unit_id=U, state="dirty"),
            ),
            "units": (hybrid.units[0].model_copy(update={"staffed_beds": 3}),),
        }
    )

    def msg(kind, subject, **value):
        return {
            "obs_id": kind + subject,
            "kind": kind,
            "subject": subject,
            "source": "unit",
            "event_time": T,
            "available_at": T,
            "value": value,
        }

    obs = [
        msg("bed", bed.id, status=bed.state, cleaning_hours={"support": [1], "weights": [1]})
        for bed in hybrid.beds
    ]
    obs.extend(
        [
            msg("stay", "outgoing", bed_id="bed-1", present=True),
            msg("medical_authorization", "outgoing", status="not_authorized"),
            msg(
                "care_profile",
                "outgoing",
                skill="IDE",
                day_minutes_per_hour=50,
                night_minutes_per_hour=50,
                status="estimated",
            ),
            msg(
                "team_capacity",
                "cleaning",
                team="cleaning",
                start=T,
                end=T + 48 * H,
                capacity=1,
                external_commitments=0,
            ),
            msg("roster_coverage", "IDE", skill="IDE", start=T, end=T + 48 * H),
        ]
    )
    profile = dict(load_profile(), unit_id=U)
    return hybrid, (build_snapshot(obs, at, profile),), profile


def test_replay_cutoff_duplicates_branch_conflicts_and_late_delivery():
    a = report()
    duplicate = a.model_copy(update={"available_at": T + H, "source": "second_feed"})
    b = report(version=2, confirmed=2, available_at=T + 2 * H)
    for order in permutations([a, b, duplicate]):
        assert state(*order) == state(a)
        assert state(*order, at=T + H) == state(a, at=T + H)
        assert state(*order, at=T + 2 * H) == state(b, at=T + 2 * H)
    conflicting = b.model_copy(update={"confirmed": 0})
    assert state(a, b, conflicting) == state(a)
    with pytest.raises(ValueError, match="Conflicting contents"):
        state(a, b, conflicting, at=T + 2 * H)
    with pytest.raises(ValueError, match="Conflicting ownership"):
        state(a, report(commitment_id="other"))
    assert state(a, report(hospital_id="other", confirmed=8)) == state(a)
    with pytest.raises(ValidationError):
        report(started_at=T + H)


def test_staffing_realized_once_confirmation_and_completion():
    hybrid, snaps, profile = inputs()
    requested = report()
    draft = project_network_commitments(state(requested), hybrid, snaps)
    assert not draft.staffing[0].shifts
    a = report(status="completed", effect_state="active", realized=1, staff_ids=("nurse",))
    applied = project_network_commitments(state(a), hybrid, snaps)
    one = applied.staffing[0]
    twice = project_network_commitments(state(a, a), applied.hybrid, (one,))
    assert twice.staffing == (one,) and len(one.shifts) == 1
    base = make_plan(one, "auto", (), "maintien")
    engine = ReferenceForecaster()
    out = engine.forecast(one, base, ForecastConfig(profile, None, (1,), T, 24))
    assert out.admissible
    assert [h.staff_scheduled["IDE"] for h in out.trajectory[:5]] == [1, 1, 1, 1, 0]
    assert a.applies_at(T + 3 * H) and not a.applies_at(T + 4 * H)
    revoked = report(version=2, status="cancelled", effect_state="revoked")
    assert not applied.replay(state(a, revoked)).staffing[0].shifts
    assert applied.staffing[0].shifts


def test_bed_reservation_and_occupied_capacity_expiry_native_replay():
    hybrid, snaps, _ = inputs()
    reserve = report(
        kind="bed_reservation",
        resource_id="extra",
        subject_id="incoming",
        status="completed",
        effect_state="active",
        confirmed=1,
        skill=None,
    )
    extra = report(
        kind="temporary_capacity",
        commitment_id="open",
        effect_id="extra-bed",
        resource_id="bed-1",
        effective_from=T - 3 * H,
        effective_until=T - H,
        status="completed",
        effect_state="active",
        realized=1,
        skill=None,
    )
    p = project_network_commitments(state(reserve, extra), hybrid, snaps)
    assert next(b for b in p.hybrid.beds if b.id == "extra").reserved_for == "incoming"
    bed = next(b for b in p.hybrid.beds if b.id == "bed-1")
    assert bed.state == "occupied" and bed.occupant == "outgoing"
    assert p.staffing[0].stays[0].stay_id == "outgoing"
    assert (p.hybrid_changes[0].minute, p.hybrid_changes[0].admissions_open) == (1, False)
    tape = FutureTape(T, p.hybrid_changes)
    trace = simulate(
        p.hybrid,
        Action(kind="no_op"),
        pathway_request().assumptions,
        seed=3,
        scenario=0,
        future=tape,
    )
    assert not score(p.hybrid, trace, expected_future=tape).violations
    assert [(e.patient_id, e.bed_id) for e in trace.events if e.kind == "admit"] == [
        ("incoming", "extra")
    ]
    assert any(z.code == "close_to_new_admissions_unrepresentable" for z in p.unsupported)


def test_cleaning_progress_uses_latest_public_estimate_and_preserves_age():
    a = report(
        kind="cleaning",
        resource_id="dirty",
        effect_state="active",
        status="in_progress",
        requested_at=T - 2 * H,
        effective_from=T - H,
        started_at=T - H,
        estimated_end=T + 2 * H,
        skill=None,
    )
    for h, remaining in [(0, 2), (1, 1), (2, None)]:
        now = T + h * H
        hybrid, snaps, _ = inputs(now)
        mapped = project_network_commitments(state(a, at=now), hybrid, snaps)
        assert mapped.ledger.commitments[0].started_at == T - H
        if remaining:
            bed = next(b for b in mapped.staffing[0].beds if b.bed_id == "dirty")
            assert bed.status == "cleaning" and bed.cleaning.support == (remaining,)
        else:
            assert any(
                item.code == "residual_cleaning_estimate_required" for item in mapped.unsupported
            )


def test_reschedule_known_departure_does_not_change_authorization():
    hybrid, snaps, _ = inputs()
    raw = report(
        kind="planned_departure",
        subject_id="outgoing",
        resource_id="bed-1",
        effective_from=T + 2 * H,
        skill=None,
    )
    projected = project_network_commitments(state(raw), hybrid, snaps)
    stay = projected.staffing[0].stays[0]
    assert stay.planned_departure == T + 2 * H
    assert stay.medical_authorization == "not_authorized"
    new = report(
        kind="planned_departure",
        subject_id="outgoing",
        resource_id="bed-1",
        effective_from=T + 3 * H,
        version=2,
        skill=None,
    )
    p = projected.replay(state(raw, new))
    assert p.staffing[0].stays[0].planned_departure == T + 3 * H
    assert p.staffing[0].snapshot_id != projected.staffing[0].snapshot_id


def test_projection_revalidates_untrusted_as_of_and_binds_effect_to_resource():
    hybrid, snaps, _ = inputs()
    valid = state(report())
    invalid = valid.model_copy(update={"commitments": (report(hospital_id="other"),)})
    with pytest.raises(ValueError, match="outside hospital"):
        project_network_commitments(invalid, hybrid, snaps)
    with pytest.raises(ValueError, match="observation cutoff"):
        CommitmentState.model_validate(
            valid.model_dump() | {"commitments": [report(available_at=T + H)]}
        )
    with pytest.raises(ValueError, match="fingerprint"):
        project_network_commitments(
            valid.model_copy(update={"fingerprint": "forged"}), hybrid, snaps
        )
    with pytest.raises(ValueError, match="ownership"):
        state(report(), report(version=2, resource_id="someone_else"))
    with pytest.raises(ValueError, match="Overlapping"):
        state(report(), report(effect_id="another_effect", commitment_id="another_request"))
    # Non-overlapping named shifts on the same resource are admissible.
    state(
        report(),
        report(
            effect_id="next",
            commitment_id="next",
            effective_from=T + 4 * H,
            effective_until=T + 6 * H,
        ),
    )


def test_explicit_capacity_end_remembers_opening_without_closing_unopened_request():
    hybrid, snaps, _ = inputs()
    opened = report(
        kind="temporary_capacity",
        resource_id="extra",
        status="completed",
        effect_state="active",
        realized=1,
    )
    stop = report(
        kind="temporary_capacity",
        resource_id="extra",
        version=2,
        status="completed",
        effect_state="ended",
        realized=0,
    )
    closed = project_network_commitments(state(opened, stop), hybrid, snaps)
    assert next(b.state for b in closed.hybrid.beds if b.id == "extra") == "closed"
    assert next(b.status for b in closed.staffing[0].beds if b.bed_id == "extra") == "closed"
    assert (
        next(
            b.state
            for b in project_network_commitments(state(stop), hybrid, snaps).hybrid.beds
            if b.id == "extra"
        )
        == "clean"
    )
    future_opened = opened.model_copy(
        update={"commitment_id": "replacement", "effect_id": "replacement"}
    )
    renewed = project_network_commitments(state(opened, stop, future_opened), hybrid, snaps)
    assert next(b.state for b in renewed.hybrid.beds if b.id == "extra") == "clean"


def test_transport_checks_subject_bed_and_pool_location():
    hybrid, snapshots, _ = inputs()
    second = Unit(id="other", staffed_beds=1, cleaning_teams=0)
    hybrid = hybrid.model_copy(update={"units": (*hybrid.units, second)})
    raw = report(
        kind="transport",
        resource_id="transport",
        subject_id="outgoing",
        skill=None,
        requested_at=T - timedelta(minutes=45),
    )
    exported = project_network_commitments(state(raw), hybrid, snapshots)
    assert exported.hybrid.discharges[0].transport_requested
    cross_unit = project_network_commitments(
        state(raw.model_copy(update={"unit_id": "other"})), hybrid, snapshots
    )
    assert not cross_unit.hybrid.discharges[0].transport_requested
    assert {i.code for i in cross_unit.unsupported} >= {
        "transport_subject_or_resource_mismatch",
        "staffing_snapshot_missing",
    }
    wrong_pool = hybrid.model_copy(
        update={
            "pools": tuple(
                p.model_copy(update={"unit_ids": ("other",)}) if p.id == "transport" else p
                for p in hybrid.pools
            )
        }
    )
    assert (
        not project_network_commitments(state(raw), wrong_pool, snapshots)
        .hybrid.discharges[0]
        .transport_requested
    )


def test_cleaning_resolution_updates_only_relevant_native_issue_and_provenance():
    hybrid, (snap,), _ = inputs()
    raw = report(
        kind="cleaning",
        resource_id="dirty",
        status="in_progress",
        effect_state="active",
        started_at=T - H,
        effective_from=T - H,
        estimated_end=T + H,
    )
    source = snap.model_copy(update={"issues": ("cleaning_duration_unknown:dirty", "unrelated")})
    p = project_network_commitments(state(raw), hybrid, (source,))
    bed = next(b for b in p.staffing[0].beds if b.bed_id == "dirty")
    assert (bed.provenance.obs_id, bed.provenance.source) == (raw.effect_id, raw.source)
    assert p.staffing[0].issues == ("unrelated",)
    pending = raw.model_copy(
        update={"status": "requested", "effect_state": "planned", "started_at": None}
    )
    assert any(
        i.code == "scheduled_cleaning_unrepresentable"
        for i in project_network_commitments(state(pending), hybrid, (snap,)).unsupported
    )
    shift = report(
        effect_state="active",
        realized=1,
        staff_ids=("nurse",),
        effective_until=T + timedelta(minutes=75),
    )
    assert any(
        i.code == "subhour_staff_presence_unrepresentable"
        for i in project_network_commitments(state(shift), hybrid, (snap,)).unsupported
    )


def test_reserved_bed_uses_staffed_capacity_and_raw_replay_releases_it():
    hybrid, snaps, _ = inputs()
    raw = report(kind="bed_reservation", resource_id="extra", subject_id="incoming")
    full = hybrid.model_copy(
        update={"units": (hybrid.units[0].model_copy(update={"staffed_beds": 1}),)}
    )
    p = project_network_commitments(state(raw), full, snaps)
    assert not next(b for b in p.hybrid.beds if b.id == "extra").reserved_for
    assert any(i.code == "reservation_conflict" for i in p.unsupported)
    p = project_network_commitments(state(raw), hybrid, snaps)
    cancel = raw.model_copy(update={"version": 2, "status": "cancelled", "effect_state": "revoked"})
    assert not next(
        b for b in p.replay(state(raw, cancel)).hybrid.beds if b.id == "extra"
    ).reserved_for


def test_native_departure_dates_are_reconciled_with_provenance_and_cancellation():
    hybrid, snaps, _ = inputs()
    raw = report(
        kind="planned_departure", resource_id="bed-1", subject_id="outgoing", effective_from=T + H
    )
    p = project_network_commitments(state(raw), hybrid, snaps)
    cancel = raw.model_copy(update={"version": 2, "status": "cancelled", "effect_state": "revoked"})
    post = project_network_commitments(state(raw, cancel), hybrid, p.staffing)
    assert post.staffing[0].stays[0].planned_departure is None
    earlier = raw.model_copy(
        update={
            "event_at": T - timedelta(minutes=20),
            "available_at": T - timedelta(minutes=20),
            "effective_from": T + 3 * H,
        }
    )
    conflicting = project_network_commitments(state(earlier), hybrid, p.staffing)
    assert conflicting.staffing[0].stays[0].planned_departure == T + H
    assert any(i.code == "newer_or_conflicting_departure_plan" for i in conflicting.unsupported)


def test_contradictory_native_bed_or_patient_rejected_even_without_commitments():
    hybrid, (snap,), _ = inputs()
    altered = tuple(
        b.model_copy(update={"status": "clean"}) if b.bed_id == "bed-1" else b for b in snap.beds
    )
    with pytest.raises(ValueError, match="Contradictory native bed"):
        project_network_commitments(state(), hybrid, (snap.model_copy(update={"beds": altered}),))
    wrong = snap.stays[0].model_copy(update={"stay_id": "another_person"})
    with pytest.raises(ValueError, match="Contradictory native occupant"):
        project_network_commitments(state(), hybrid, (snap.model_copy(update={"stays": (wrong,)}),))
