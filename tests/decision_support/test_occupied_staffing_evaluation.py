"""Hand-calculated independent checks for the occupied-shift outcome meter."""

from dataclasses import replace

import numpy as np

from scripts.evaluate_occupied_staffing import Shift, meter, origin_for


def test_physical_costs_include_travel_waiting_and_one_admission_task() -> None:
    origin = replace(
        origin_for(0, 0, 0),
        resident_care=np.array([[135, 0], [48, 0], [0, 0]]),
        floor=3,
    )
    shift = Shift(np.zeros((3, 2, 4), dtype=int), present=True, finish=1)
    costs, breaches = meter(origin, shift)
    # B waits one hour (72 minutes). Admitting at h1 adds 20 IDE task minutes.
    # With one stationary IDE, shortages after admission are 62, 42, 42.
    np.testing.assert_array_equal(costs[0], [0, 72 + 62 + 42 + 42, 0])
    # The loan covers B after travel. One shortage of 2 minutes remains at h1.
    np.testing.assert_array_equal(costs[1], [4 * 15, 72 + 2, 0])
    np.testing.assert_array_equal(breaches, [0, 4, 4])

    absent, absent_breaches = meter(origin, replace(shift, present=False))
    for plan in range(3):
        np.testing.assert_array_equal(absent[plan], [60, 218, 0])
    np.testing.assert_array_equal(absent_breaches, [4, 4, 4])


def test_incompatible_or_too_late_bed_does_not_generate_an_admission() -> None:
    origin = replace(
        origin_for(0, 0, 0),
        resident_care=np.zeros((3, 2), dtype=int),
    )
    shift = Shift(np.zeros((3, 2, 4), dtype=int), present=True, finish=1)
    incompatible, _ = meter(replace(origin, compatible=False), shift)
    terminal, _ = meter(origin, replace(shift, finish=4))
    np.testing.assert_array_equal(incompatible, terminal)
    for plan in range(3):
        np.testing.assert_array_equal(terminal[plan], [0, 4 * 72 + 20, 0])
    empty, _ = meter(replace(origin, queue=False), shift)
    assert not empty.any()
