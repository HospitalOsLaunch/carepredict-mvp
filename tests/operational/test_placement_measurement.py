from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from hospitalos.operational.placement_measurement import PlacementReceipt, fit_placement_delays

START = datetime(2025, 1, 1, tzinfo=UTC)


def t(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def receipt(i: str, end: float, *, done: bool = True, version: int = 1) -> PlacementReceipt:
    return PlacementReceipt(
        hospital_id="h",
        unit_id="w",
        bed_id="bed",
        cycle_id=i,
        request_id=i,
        source="ward",
        version=version,
        bed_ready_at=t(0),
        assigned_at=t(3),
        request_ready_at=t(10),
        observed_through=t(end),
        installed_at=t(end) if done else None,
        available_at=t(end + version),
    )


def test_km_tied_censoring_and_unresolved_tail() -> None:
    rows = [
        receipt("a", 25),
        receipt("b", 25, done=False),
        receipt("c", 40),
        receipt("d", 100, done=False),
    ]
    fitted = fit_placement_delays(rows, unit_id="w", as_of=t(150), horizon_minutes=60)
    assert fitted.support == (15, 30, 60)
    law = fitted.as_delay()
    assert (law.support, law.weights, law.valid_horizon_minutes) == (
        fitted.support,
        fitted.weights,
        60,
    )
    assert fitted.weights == pytest.approx((0.25, 0.375, 0.375))
    assert fitted.probability_still_waiting_at_horizon == pytest.approx(0.375)
    assert fitted.placement_restricted_mean_minutes == pytest.approx(37.5)
    assert fitted.raw_restricted_mean_minutes == pytest.approx(43.75)


def test_repeat_receipts_late_revisions_and_subminute_delays() -> None:
    a = receipt("a", 20.1)
    revised = receipt("a", 80, version=2)
    original = fit_placement_delays([a, a, revised], unit_id="w", as_of=t(70), horizon_minutes=60)
    assert original.support == (11,)
    assert original.placement_restricted_mean_minutes == pytest.approx(10.1)
    assert original.cycles == 1
    after = fit_placement_delays([revised, a], unit_id="w", as_of=t(100), horizon_minutes=60)
    assert after.support == (60,)
    assert after.probability_still_waiting_at_horizon == 1


def test_unidentifiable_conflicting_or_invalid_receipts() -> None:
    with pytest.raises(ValueError, match="Follow-up"):
        fit_placement_delays(
            [receipt("a", 25, done=False)], unit_id="w", as_of=t(130), horizon_minutes=120
        )
    with pytest.raises(ValueError, match="Conflicting"):
        fit_placement_delays(
            [receipt("a", 23), receipt("a", 25)], unit_id="w", as_of=t(130), horizon_minutes=120
        )
    a = receipt("a", 20)
    with pytest.raises(ValidationError):
        PlacementReceipt.model_validate({**a.model_dump(), "installed_at": t(4)})
    with pytest.raises(ValueError, match="single assigned"):
        fit_placement_delays(
            [a, a.model_copy(update={"bed_id": "other", "cycle_id": "different"})],
            unit_id="w",
            as_of=t(120),
            horizon_minutes=30,
        )
    with pytest.raises(ValueError, match="one hospital"):
        fit_placement_delays(
            [a, a.model_copy(update={"hospital_id": "other"})],
            unit_id="w",
            as_of=t(120),
            horizon_minutes=30,
        )


def test_late_correction_moves_a_bed_cycle_between_units_once() -> None:
    original = receipt("cycle", 30)
    moved = original.model_copy(
        update={"version": 2, "unit_id": "next", "bed_id": "renamed", "available_at": t(60)}
    )
    past = [original, moved, receipt("control", 28)]
    assert fit_placement_delays(past, unit_id="w", as_of=t(45), horizon_minutes=40).cycles == 2
    assert fit_placement_delays(past, unit_id="w", as_of=t(80), horizon_minutes=40).cycles == 1
    assert fit_placement_delays(past, unit_id="next", as_of=t(80), horizon_minutes=40).cycles == 1
