"""Adversarial journal checks for replay, chronology and actual resource exposures."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from hospitalos.latent_world.contract import Commitment, Origin
from hospitalos.latent_world.sequential_contract import (
    DecisionStep,
    OperationalCommitment,
    append_step,
)
from hospitalos.latent_world.sequential_risk import content_hash
from scripts.sequential_data import SequentialWorld


def _origin(origin: Origin, **changes: Any) -> Origin:
    return Origin.model_validate({**origin.model_dump(), **changes})


def _record(world: SequentialWorld, *, intervene: bool = False) -> DecisionStep:
    before = world.origin
    action = world.admissible_actions()[2] if intervene else ()
    tick = world.tick
    after = world.step(action)
    return DecisionStep(
        site_id=before.hospital_id,
        episode_id="guard-1",
        bulletin_id=f"bulletin-{tick}",
        tick=tick,
        model_hash=content_hash({"model": "synthetic-development"}),
        before=before,
        after=after,
        proposed=action,
        accepted=action,
        executed=action,
        reason="test executed action" if action else "maintain inherited commitments",
    )


@pytest.fixture(scope="module")
def steps() -> tuple[DecisionStep, DecisionStep]:
    world = SequentialWorld(30080)
    first = _record(world, intervene=True)
    second = _record(world)
    assert first.after.commitments and second.after.commitments
    return first, second


def _reservation(step: DecisionStep, *, identity: str = "transport-1") -> OperationalCommitment:
    return OperationalCommitment(
        identity,
        "vehicle-1",
        "transport",
        step.before.at,
        step.before.at + timedelta(minutes=10),
        step.before.at + timedelta(hours=2),
    )


def test_reading_and_replaying_a_bulletin_never_reexecutes_or_changes_stocks(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, second = steps
    empty: tuple[DecisionStep, ...] = ()
    assert first.to_dict()["executed"]
    assert empty == ()
    journal = append_step(empty, first)
    before_fingerprint = journal[0].fingerprint
    replay = append_step(journal, first)
    assert replay is journal
    assert journal[0].fingerprint == before_fingerprint
    continued = append_step(journal, second)
    assert len(continued) == 2 and continued[-1].before == first.after
    with pytest.raises(ValueError, match="rewritten"):
        append_step(journal, replace(first, reason="changed after the result"))


def test_new_action_and_new_commitment_have_a_bijection(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, _ = steps
    c = first.after.commitments[0]
    duplicate = Commitment.model_validate({**c.model_dump(), "commitment_id": "second-copy"})
    with pytest.raises(ValueError, match="correspond"):
        replace(first, after=_origin(first.after, commitments=(c, duplicate)))
    with pytest.raises(ValueError, match="correspond"):
        replace(first, after=_origin(first.after, commitments=()))
    with pytest.raises(ValueError, match="Duplicate executed"):
        replace(
            first,
            proposed=first.proposed * 2,
            accepted=first.accepted * 2,
            executed=first.executed * 2,
        )
    with pytest.raises(ValueError, match="unexecuted"):
        replace(first, accepted=(), executed=())


def test_new_commitment_cannot_shift_its_absolute_effect_or_availability(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, _ = steps
    c = first.after.commitments[0]
    for changes in (
        {"reference_at": first.before.at + timedelta(minutes=15)},
        {"reference_at": None},
        {"available_at": first.before.at + timedelta(minutes=15)},
    ):
        changed = Commitment.model_validate({**c.model_dump(), **changes})
        with pytest.raises(ValueError, match="unexecuted"):
            replace(first, after=_origin(first.after, commitments=(changed,)))


def test_inherited_actions_must_keep_identity_window_and_anchor(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    _, second = steps
    c = second.before.commitments[0]
    with pytest.raises(ValueError, match="lost or changed"):
        replace(second, after=_origin(second.after, commitments=()))
    changed = Commitment.model_validate({**c.model_dump(), "end_min": c.end_min + 30})
    with pytest.raises(ValueError, match="lost or changed|rewritten"):
        replace(second, after=_origin(second.after, commitments=(changed,)))
    legacy = Commitment.model_validate({**c.model_dump(), "reference_at": None})
    with pytest.raises(ValueError, match="absolute anchor"):
        replace(
            second,
            before=_origin(second.before, commitments=(legacy,)),
            after=_origin(second.after, commitments=(legacy,)),
        )


def test_cancellations_are_known_unique_and_absent_from_the_following_state(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    _, second = steps
    identity = second.before.commitments[0].commitment_id
    after = _origin(second.after, commitments=())
    cancelled = replace(second, after=after, cancelled_commitments=(identity,))
    assert not cancelled.after.commitments
    with pytest.raises(ValueError, match="Duplicate|duplicate|unique"):
        replace(second, after=after, cancelled_commitments=(identity, identity))
    with pytest.raises(ValueError, match="remain active"):
        replace(second, cancelled_commitments=(identity,))
    with pytest.raises(ValueError, match="unknown"):
        replace(second, cancelled_commitments=("not-known",))


def test_reservations_need_explicit_execution_and_cannot_be_executed_twice(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, second = steps
    booking = _reservation(first)
    with pytest.raises(ValueError, match="explicitly executed"):
        replace(first, reservations_after=(booking,))
    valid = replace(first, reservations_after=(booking,), executed_reservations=(booking,))
    assert valid.to_dict()["executed_reservations"][0]["id"] == booking.commitment_id
    carried = replace(second, reservations_before=(booking,), reservations_after=(booking,))
    assert carried.reservations_after == valid.reservations_after
    with pytest.raises(ValueError, match="again"):
        replace(carried, executed_reservations=(booking,))
    with pytest.raises(ValueError, match="lost or changed"):
        replace(carried, reservations_after=())
    duplicate_asset = replace(booking, commitment_id="same-vehicle-second-booking")
    with pytest.raises(ValueError, match="Overlapping"):
        replace(
            first,
            reservations_after=(booking, duplicate_asset),
            executed_reservations=(booking, duplicate_asset),
        )


def test_future_bookings_and_naive_time_cannot_enter_the_decision(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, _ = steps
    booking = _reservation(first)
    future = replace(booking, available_at=first.before.at + timedelta(minutes=5))
    with pytest.raises(ValueError, match="unavailable"):
        replace(first, reservations_after=(future,), executed_reservations=(future,))
    with pytest.raises(ValueError, match="timezone"):
        replace(booking, available_at=booking.available_at.replace(tzinfo=None))


def test_an_expiring_nursing_commitment_cannot_be_resurrected_under_its_old_id() -> None:
    world = SequentialWorld(30081)
    _record(world, intervene=True)
    _record(world)
    _record(world)
    expiring = _record(world)
    assert expiring.before.commitments and not expiring.after.commitments
    c = expiring.before.commitments[0]
    revived = Commitment.model_validate({**c.model_dump(), "end_min": c.end_min + 120})
    with pytest.raises(ValueError, match="lost or changed|expired|changed|resurrect"):
        replace(expiring, after=_origin(expiring.after, commitments=(revived,)))


def test_an_expiring_reservation_cannot_be_resurrected_under_its_old_id(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    _, second = steps
    expires = OperationalCommitment(
        "expiring-transport",
        "vehicle-1",
        "transport",
        second.before.at - timedelta(minutes=30),
        second.before.at - timedelta(minutes=10),
        second.after.at,
    )
    replace(second, reservations_before=(expires,))
    revived = replace(expires, end_at=expires.end_at + timedelta(hours=2))
    with pytest.raises(ValueError, match="lost or changed|expired|changed|resurrect"):
        replace(second, reservations_before=(expires,), reservations_after=(revived,))


def test_a_journal_cannot_jump_in_time_or_cross_sites(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, second = steps
    journal = (first,)
    foreign = _record(SequentialWorld(30082))
    with pytest.raises(ValueError, match="site and one episode"):
        append_step(journal, replace(foreign, bulletin_id="foreign", tick=1))
    with pytest.raises(ValueError, match="initial state"):
        append_step(journal, replace(second, tick=3))
    with pytest.raises(ValueError, match="first decision"):
        append_step((), second)
    with pytest.raises(ValueError, match="boundaries"):
        replace(first, site_id="S-other")
    alternative = SequentialWorld(30080, seed=99712)
    alternative.step(())
    incompatible = _record(alternative)
    with pytest.raises(ValueError, match="initial state"):
        append_step(journal, incompatible)


def test_prefix_and_asof_information_cannot_be_changed_after_observation(
    steps: tuple[DecisionStep, DecisionStep],
) -> None:
    first, _ = steps
    altered = first.after.model_dump()
    altered["history"][0]["wards"]["U0"]["waiting"] += 1
    with pytest.raises(ValueError, match="prefix"):
        replace(first, after=Origin.model_validate(altered))
    late = first.before.model_dump()
    late["history"][-1]["available_at"] = first.before.at + timedelta(minutes=1)
    with pytest.raises(ValueError, match="received by this origin"):
        Origin.model_validate(late)
    delayed_before = _origin(first.before, at=first.before.at + timedelta(minutes=5))
    delayed_after = _origin(first.after, at=first.after.at + timedelta(minutes=5))
    with pytest.raises(ValueError, match="complete observed"):
        replace(first, before=delayed_before, after=delayed_after)


@pytest.mark.parametrize("access", ["serialize", "fingerprint", "append", "replay"])
def test_nested_frame_mutation_is_rejected_at_every_journal_boundary(access: str) -> None:
    step = _record(SequentialWorld(30083), intervene=True)
    journal = append_step((), step)
    recorded_fingerprint = step.fingerprint
    wards = step.after.history[-1].wards
    wards["U0"] = wards["U0"].model_copy(update={"waiting": wards["U0"].waiting + 1})
    assert recorded_fingerprint
    with pytest.raises(ValueError, match="contents changed"):
        if access == "serialize":
            step.to_dict()
        elif access == "fingerprint":
            _ = step.fingerprint
        elif access == "append":
            append_step((), step)
        else:
            append_step(journal, step)


def test_append_checks_older_records_outside_the_latest_observation_window() -> None:
    world = SequentialWorld(30084)
    first = _record(world, intervene=True)
    second = _record(world)
    journal = append_step(append_step((), first), second)
    third = _record(world)
    # This first historical frame has left every later observation window.
    wards = first.before.history[0].wards
    wards["U0"] = wards["U0"].model_copy(update={"waiting": wards["U0"].waiting + 3})
    second.check_integrity()
    third.check_integrity()
    with pytest.raises(ValueError, match="contents changed"):
        append_step(journal, third)
    with pytest.raises(ValueError, match="contents changed"):
        append_step(journal, second)


def test_serialized_snapshot_does_not_expose_a_mutable_reference_to_the_record() -> None:
    step = _record(SequentialWorld(30085))
    original = step.fingerprint
    payload = step.to_dict()
    payload["after"]["history"][-1]["wards"]["U0"]["waiting"] += 7
    assert step.fingerprint == original
    assert content_hash(payload) != original
