"""Temporal isolation and paired synthetic outcomes for residual correction."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from scripts import latent_residual_data as data
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_resource_training_data import outcomes as previous_outcomes
from scripts.latent_resource_training_data import plans


def test_site_history_precedes_scoring_and_uses_distinct_stays() -> None:
    train, select, dev = map(set, (data.TRAIN, data.SELECT, data.DEV))
    assert not (train & select or train & dev or select & dev)
    for site in (min(train), min(select), min(dev)):
        past = [data.request(site, e, history=True) for e in range(data.HISTORY)]
        scored = [data.request(site, e) for e in range(data.split(site)[0])]
        all_origins = past + scored
        assert len(past) == 6
        assert all(
            a.origin.at + timedelta(hours=8) < b.origin.at
            for a, b in zip(all_origins[:-1], all_origins[1:], strict=True)
        )
        assert all(
            q.origin.hospital_id == scored[0].origin.hospital_id
            and q.origin.wards == scored[0].origin.wards
            for q in all_origins
        )
        ids = [s.id for q in all_origins for s in q.stays]
        assert len(set(ids)) == len(ids)
        assert len({q.seed for q in all_origins}) == len(all_origins)
    with pytest.raises(ValueError):
        data.request(9300)
    with pytest.raises(ValueError):
        data.request(min(dev), 1)


def test_peer_pressure_is_delayed_bounded_and_decays() -> None:
    law = data.LaggedPressure()
    beds = np.array([12.0, 12.0])
    staff = beds / 4
    zeros = np.zeros(2)
    # Two arrivals give zero pressure on a twelve-bed ward at nominal staffing.
    flow = np.full(2, 2.0)
    initial = law(beds, staff, np.array([100.0, 0.0]), flow, zeros)
    second = law(beds, staff, zeros, flow, zeros)
    third = law(beds, staff, zeros, flow, zeros)
    np.testing.assert_array_equal(initial, zeros)
    np.testing.assert_allclose(second, [0.0, -0.7])
    np.testing.assert_allclose(third, 0.65 * second)
    for _ in range(100):
        assert np.max(np.abs(law(beds, staff, beds, flow, zeros))) <= 2


def test_paired_worlds_keep_independent_meter_and_shared_innovations() -> None:
    site = data.TRAIN.start
    req = data.request(site)
    index = data.HISTORY
    control, coupled = data.outcomes(req, site, index, 3, history=False)
    expected, _ = previous_outcomes(req, site, index, 3, plans(req))
    np.testing.assert_array_equal(control, expected)
    np.testing.assert_array_equal(control[:, :, 0], coupled[:, :, 0])
    np.testing.assert_array_equal(control[..., 3], coupled[..., 3])
    assert np.any(control[..., 4] != coupled[..., 4])
    for worlds in (control, coupled):
        for j in range(len(plans(req))):
            np.testing.assert_array_equal(worlds[:, 0, ..., 3], worlds[:, j, ..., 3])
            check_conservation(req, np.swapaxes(worlds[:, j], 0, 1))


def test_cache_resumes_and_rejects_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = data.TRAIN.start
    monkeypatch.setattr(data, "TRAIN", range(site, site + 1))
    monkeypatch.setattr(data, "SELECT", range(0))
    monkeypatch.setattr(data, "DEV", range(0))
    data.corpus(tmp_path)
    for world in data.WORLDS:
        past = list(data.records(tmp_path, site, world, history=True))
        assert len(past) == 6 and all(p.shape == (1, 1, 16, 2, 8) for _, p in past)
        for req, m in data.records(tmp_path, site, world):
            assert m.shape == (6, len(plans(req)), 16, 2, 8)
    file = tmp_path / f"{site}-0.npz"
    before = file.stat().st_mtime_ns
    data.corpus(tmp_path)
    assert file.stat().st_mtime_ns == before
    with pytest.raises(ValueError, match="Unknown synthetic world"):
        list(data.records(tmp_path, site, "other"))
    with np.load(file, allow_pickle=False) as stored:
        arrays = dict(stored)
    arrays["control"][0, 0, 0, 0, 0] += 1
    np.savez(file, **arrays)
    with pytest.raises(ValueError, match="Stale"):
        data.corpus(tmp_path)
