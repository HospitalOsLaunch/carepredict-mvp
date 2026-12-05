"""Development partitions, causal pressure, shared menus and independent controls."""

from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import available_staff, initial_state
from scripts import selection_data as d
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime_data import incoming
from scripts.latent_resource_training_data import plans


def test_partitions_separate_sites_and_outcome_availability() -> None:
    assert len(set(d.SITES)) == len(d.SITES) == 84
    for earlier, later in ((d.TRAIN, d.CAL), (d.CAL, d.TEST), (d.CAL, d.STRESS)):
        assert max(map(d.available_at, earlier)) < d.origin(later.start, -d.WARM).origin.at
    for group in (d.TRAIN, d.CAL, d.TEST):
        kinds = {d.describe(s)["mechanism"] for s in group}
        assert kinds == {"off", "on", "rising", "falling"}
    assert all(d.describe(s)["mechanism"] == "reversal" for s in d.STRESS)
    with pytest.raises(ValueError):
        d.origin(12100, 0)
    with pytest.raises(ValueError):
        d.origin(d.TEST.start, -d.WARM - 1)


def test_delayed_labels_can_be_missing_and_reordered() -> None:
    for group in (d.TRAIN, d.STRESS):
        missing = reordered = 0
        for site in group:
            start = d.DATES[d.split(site)]
            previous = start
            for j in range(16):
                times = d.receipt(site, 0, j)
                if times is None:
                    missing += 1
                    continue
                release, recorded = times
                assert start + (j + 1) * d.HALF <= release <= recorded < d.available_at(site)
                reordered += int(recorded < previous)
                previous = recorded
                warm = d.receipt(site, -1, j)
                assert warm and warm[1] < start
        assert missing and reordered


def test_gradual_change_continues_into_future_without_entering_request() -> None:
    site, tick = 13102, 4
    req = d.origin(site, 0)
    params = d.describe(site)
    assert d.strength(site, -1) == d.strength(site, params["start"]) == 0
    assert 0 < d.strength(site, tick) < d.strength(site, tick + 8)
    assert d.strength(d.STRESS.start, -1) > 0 > d.strength(d.STRESS.start, 31)
    x = d.observed(site, 0)
    previous = x.copy()
    x[:] = 999
    np.testing.assert_array_equal(previous, d.observed(site, 0))
    # The query constructor only needs the observed prefix. It cannot consult
    # the hidden schedule, a future event, or even the withheld detailed feed.
    with (
        patch.object(d, "strength", side_effect=AssertionError),
        patch.object(d, "_observed", side_effect=AssertionError),
    ):
        current = d.probe(site, tick, previous[:tick])
    assert current.origin.at == req.origin.at + tick * d.HALF
    assert current.origin.wards == req.origin.wards and current.origin.edges == req.origin.edges
    assert current.origin.at + timedelta(hours=8) < d.available_at(site)
    np.testing.assert_array_equal(initial_state(current), previous[tick - 1, :, :3])
    assert req.origin.commitments and current.bed_turnover
    np.testing.assert_allclose(
        available_staff(current, ())[: 16 - tick], available_staff(req, ())[tick:]
    )
    dirty = Counter(j.unit_id for j in current.bed_turnover.jobs)
    assert [dirty[w.id] for w in current.origin.wards] == previous[tick - 1, :, 6].tolist()
    with pytest.raises(ValueError, match="prefix"):
        d.probe(site, tick, previous)


def test_controls_carry_only_lagged_pressure_from_factual_history() -> None:
    site, tick = 13102, 4
    req = d.origin(site, 0)
    x = d.observed(site, 0)
    beds = np.asarray([w.beds for w in req.origin.wards])
    staff = available_staff(req, ())
    links = incoming(req)
    expected = np.zeros(3)
    for j, row in enumerate(x[:tick]):
        pressure = np.tanh(
            2 * (1 - 4 * staff[j] / beds)
            + 6 * row[:, 6] / beds
            + 3 * (row[:, 3] + row[:, 5]) / beds
            - 0.5
        )
        expected = 0.65 * expected - 0.7 * (links @ pressure)
    assert np.any(expected != 0)
    # Alter every future detail. The carried state must be exactly unchanged.
    x[tick:] = 999
    with patch.object(d, "_observed", return_value=x):
        actual = d._offset(site, tick)
    np.testing.assert_allclose(actual, expected)
    law = d.Law(site, tick, req, actual)
    zeros = np.zeros(3)
    np.testing.assert_allclose(
        law(beds, staff[tick], zeros, zeros, zeros), d.strength(site, tick) * expected
    )


def test_empty_ward_keeps_cleaning_but_has_no_fictitious_transport_demand() -> None:
    site, tick = 13306, 4
    x = d.observed(site, 0)
    assert x[tick - 1, 2, 1] == 0
    req = d.probe(site, tick, x[:tick])
    menu = plans(req)
    assert [p.priority for p in menu if p.priority] == ["U0", "U1"]
    assert [p.cleaning.unit_id for p in menu if p.cleaning] == ["U0", "U1", "U2"]
    assert all(s.unit_id != "U2" for s in req.stays)
    assert menu[0].name == "no_op"
    assert req.origin.history[-1].wards["U2"].occupied == 0


@pytest.mark.parametrize(
    ("site", "tick", "j"), [(13102, 4, 7), (13200, 9, 24), (13306, 4, 9), (13411, 15, 32)]
)
def test_paired_vectorized_paths_match_independent_meter(site: int, tick: int, j: int) -> None:
    req = d.probe(site, tick, d.observed(site, 0)[:tick])
    y = d.batched(req, site, tick, j)
    np.testing.assert_array_equal(y, d.draw(req, site, tick, j))
    for path in y:
        check_conservation(req, path)
        np.testing.assert_array_equal(path[..., 3], y[0, ..., 3])


def test_disk_controls_reject_changed_request_and_damaged_trajectory(tmp_path: Path) -> None:
    site, tick = 13100, 9
    req = d.probe(site, tick, d.observed(site, 0)[:tick])
    d.generate(tmp_path, site, tick)
    y = d.controls(tmp_path, site, tick, req)
    assert y.shape == (d.DRAWS, len(plans(req)), 16, 3, 8)
    with pytest.raises(ValueError, match="stale"):
        d.controls(tmp_path, site, tick, req.model_copy(update={"samples": 8}))
    file = d.file_for(tmp_path, site, tick)
    with np.load(file, allow_pickle=False) as z:
        payload = dict(z)
    payload["truth"][0, 0, 0, 0, 0] += 1
    np.savez_compressed(file, **payload)
    with pytest.raises(ValueError, match="stale"):
        d.controls(tmp_path, site, tick, req)
