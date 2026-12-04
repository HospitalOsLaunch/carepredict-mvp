"""Causal timing, paired physical perturbations and independent combined-plan controls."""

from collections import Counter
from datetime import timedelta
from unittest.mock import patch

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import available_staff, initial_state
from scripts import selection_data
from scripts import shift14_data as d
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime_data import incoming
from scripts.latent_resource_training_data import Plan, plans


def test_development_partitions_and_dates_exclude_previous_sites_and_future_calibration() -> None:
    assert len(set(d.SITES)) == len(d.SITES) == 48
    assert set(d.SITES).isdisjoint(selection_data.SITES)
    assert max(map(d.available_at, d.CAL)) < d.origin(d.TEST.start, -d.WARM).origin.at
    assert (
        d.available_at(d.TEST.start)
        > d.origin(d.TEST.start, 0).origin.at + (max(d.TICKS) + 16) * d.HALF
    )
    with pytest.raises(ValueError):
        d.observed(d.CAL.start, 0, "shift")
    with pytest.raises(ValueError):
        d.describe(d.TEST.start, "unseen")
    with pytest.raises(ValueError):
        d.origin(selection_data.TEST.start, 0)


def test_change_is_unobservable_at_boundary_and_independent_of_label_delivery() -> None:
    site = d.TEST.start
    tick = d.CHANGE
    stable = d.observed(site, 0, "stable")
    shift = d.observed(site, 0, "shift")
    assert not np.array_equal(stable[tick:], shift[tick:])
    np.testing.assert_array_equal(stable[..., 3], shift[..., 3])
    req = d.probe(site, tick, stable[:tick])
    for c in d.CONDITIONS:
        changed = c in ("shift", "both")
        assert d.strength(site, tick - 1, c) > 0
        assert (d.strength(site, tick, c) < 0) == changed
        np.testing.assert_array_equal(d.observed(site, -1, c), d.observed(site, -1, "stable"))
        x = d.observed(site, 0, c)
        np.testing.assert_array_equal(x, shift if changed else stable)
        np.testing.assert_array_equal(x[:tick], stable[:tick])
        assert d.probe(site, tick, x[:tick]) == req
        assert d.delivered(site, 0, req.origin.at, c) == d.delivered(
            site, 0, req.origin.at, "stable"
        )
        x[:] = 0
        np.testing.assert_array_equal(d.observed(site, 0, c), shift if changed else stable)


def test_extra_label_outage_never_advances_receipt_or_changes_preboundary_rows() -> None:
    missing = reordered = 0
    for site in d.TEST:
        at = d.DATES["test"]
        previous = at
        for j in range(16):
            regular = d.receipt(site, 0, j, "stable")
            delayed = d.receipt(site, 0, j, "delay")
            assert regular == d.receipt(site, 0, j, "shift")
            assert delayed == d.receipt(site, 0, j, "both")
            assert regular and at + (j + 1) * d.HALF <= regular[0] <= regular[1] < d.available_at(
                site
            )
            reordered += int(regular[1] < previous)
            previous = regular[1]
            if j < d.CHANGE:
                assert delayed == regular
            elif delayed is None:
                missing += 1
            else:
                assert delayed[0] == regular[0]
                assert max(regular[1], at + d.RESUME * d.HALF) <= delayed[1] < d.available_at(site)
    assert missing and reordered


def test_as_of_delivery_includes_equal_receipts_once_and_excludes_permanent_gaps() -> None:
    site = 14201
    start = d.origin(site, 0).origin.at
    boundary = start + d.RESUME * d.HALF
    earlier = boundary - timedelta(microseconds=1)
    old = d.delivered(site, 0, earlier, "both")
    delta = d.delivered(site, 0, boundary, "both", after=earlier)
    whole = d.delivered(site, 0, boundary, "both")
    assert old and delta and whole
    assert all(r.index < d.CHANGE for r in old.intervals)
    assert all(r.recorded == boundary and r.index >= d.CHANGE for r in delta.intervals)
    assert old.intervals + delta.intervals == whole.intervals
    assert d.delivered(site, 0, boundary, "both", after=boundary) is None
    final = d.delivered(site, 0, d.available_at(site), "both")
    assert final
    received = {r.index for r in final.intervals}
    assert received == {i for i in range(16) if d.receipt(site, 0, i, "both") is not None}
    assert len(received) < 16
    with pytest.raises(ValueError):
        d.delivered(site, 0, earlier, "both", after=boundary)
    with pytest.raises(ValueError):
        d.delivered(site, 0, start.replace(tzinfo=None), "both")


def test_probe_uses_only_past_public_state_and_preserves_dated_capacity() -> None:
    site, tick = 14203, 9
    baseline = d.origin(site, 0)
    x = d.observed(site, 0, "both")
    with (
        patch.object(d, "observed", side_effect=AssertionError),
        patch.object(d, "strength", side_effect=AssertionError),
        patch.object(d, "receipt", side_effect=AssertionError),
    ):
        r = d.probe(site, tick, x[:tick])
        with pytest.raises(ValueError):
            d.probe(site, tick, x)
    assert r.origin.at == baseline.origin.at + tick * d.HALF
    np.testing.assert_array_equal(initial_state(r), x[tick - 1, :, :3])
    np.testing.assert_allclose(
        available_staff(r, ())[: 16 - tick], available_staff(baseline, ())[tick:]
    )
    assert r.bed_turnover
    blocked = Counter(j.unit_id for j in r.bed_turnover.jobs)
    assert [blocked[w.id] for w in r.origin.wards] == x[tick - 1, :, 6].tolist()


def test_hidden_pressure_uses_factual_prefix_and_switches_before_first_future_admission() -> None:
    site, tick = 14202, d.CHANGE
    x = d.observed(site, 0, "stable")
    req = d.origin(site, 0)
    beds = np.array([w.beds for w in req.origin.wards], dtype=float)
    staff = available_staff(req, ())
    offset = np.zeros(3)
    for i, row in enumerate(x[:tick]):
        pressure = np.tanh(
            2 * (1 - 4 * staff[i] / beds)
            + 6 * row[:, 6] / beds
            + 3 * (row[:, 3] + row[:, 5]) / beds
            - 0.5
        )
        offset = 0.65 * offset - 0.7 * (incoming(req) @ pressure)
    assert np.any(offset)
    for c in d.CONDITIONS:
        actual = d._offset(site, tick, c)
        np.testing.assert_allclose(actual, offset)
        law = d.Law(site, tick, req, c, actual)
        zeros = np.zeros(3)
        np.testing.assert_allclose(
            law(beds, staff[tick], zeros, zeros, zeros), d.strength(site, tick, c) * offset
        )


@pytest.mark.parametrize(
    ("site", "tick", "condition", "number"),
    [(14100, 4, "stable", 1), (14201, 9, "shift", 32), (14223, 15, "both", 99)],
)
def test_joint_plans_have_exact_scalar_parity_and_menu_invariant_randomness(
    site: int, tick: int, condition: str, number: int
) -> None:
    req = d.probe(site, tick, d.observed(site, 0, condition)[:tick])
    menu = plans(req)
    cleaning = next(p.cleaning for p in menu if p.cleaning)
    dispatch = next(p.priority for p in menu if p.priority)
    moves = next((p.moves for p in menu if p.moves), ())
    if site == 14100:
        assert moves
    menu.append(Plan("joint", moves, cleaning, dispatch))
    x = d.batched(req, site, tick, number, condition, menu)
    np.testing.assert_array_equal(x, d.draw(req, site, tick, number, condition, menu))
    np.testing.assert_array_equal(
        x[::-1], d.batched(req, site, tick, number, condition, menu[::-1])
    )
    np.testing.assert_array_equal(x[:1], d.batched(req, site, tick, number, condition, menu[:1]))
    if site in d.TEST:
        other = "shift" if condition == "both" else "both"
        np.testing.assert_array_equal(x, d.batched(req, site, tick, number, other, menu))
    for path in x:
        check_conservation(req, path)
        np.testing.assert_array_equal(path[..., 3], x[0, ..., 3])


def test_control_origin_and_tape_collisions_rejected() -> None:
    site, tick = 14200, 4
    req = d.probe(site, tick, d.observed(site, 0, "stable")[:tick])
    for f in (d.batched, d.draw):
        for n in (0, 100, True):
            with pytest.raises(ValueError):
                f(req, site, tick, n, "stable", plans(req))
        with pytest.raises(ValueError):
            f(req, site + 1, tick, 1, "stable", plans(req))
        with pytest.raises(ValueError):
            f(req, site, tick, 1, "stable", [])
