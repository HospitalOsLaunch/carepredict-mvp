"""Three-unit regime panels. The factual path and scoring tapes stay distinct."""

from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from scripts import latent_regime_data as data
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_resource_training_data import plans


def test_chronology_fixed_layout_and_distinct_censuses() -> None:
    site = data.SITES.start
    requests = [data.request(site, i) for i in range(data.WARM + data.STEPS)]
    seen: set[str] = set()
    for i, req in enumerate(requests):
        assert req.origin.at == data.START + timedelta(days=i)
        assert req.origin.wards == requests[0].origin.wards
        assert req.origin.edges == requests[0].origin.edges
        assert req.horizon_hours == 8 and req.samples == 32
        assert len(req.origin.wards) == 3
        assert {p.priority for p in plans(req)} == {None, "U0", "U1", "U2"}
        ids = {s.id for s in req.stays}
        assert ids and seen.isdisjoint(ids)
        seen.update(ids)
    with pytest.raises(ValueError):
        data.request(site, data.WARM + data.STEPS)
    with pytest.raises(ValueError):
        data.request(10300, 0)


def test_directed_pressure_is_delayed_weighted_and_not_self_applied() -> None:
    req = data.request(data.SITES.start, 0)
    links = data.incoming(req)
    np.testing.assert_allclose(links.sum(axis=1), 1)
    np.testing.assert_array_equal(links.diagonal(), 0)
    for i, ward in enumerate(req.origin.wards):
        edges = {e.source: e.weight for e in req.origin.edges if e.target == ward.id}
        for j, peer in enumerate(req.origin.wards):
            assert links[i, j] == pytest.approx(edges.get(peer.id, 0) / sum(edges.values()))
    law = data.PeerPressure(links)
    beds = np.full(3, 12.0)
    flow = np.full(3, 2.0)
    zero = np.zeros(3)
    initial = law(beds, beds / 4, np.array([2.0, 0.0, 0.0]), flow, zero)
    response = law(beds, beds / 4, zero, flow, zero)
    decay = law(beds, beds / 4, zero, flow, zero)
    np.testing.assert_array_equal(initial, zero)
    np.testing.assert_allclose(response, -0.7 * links[:, 0] * np.tanh(1.0))
    np.testing.assert_allclose(decay, 0.65 * response)


@pytest.mark.parametrize(("site", "i", "number"), [(11100, 6, 1), (11101, 14, 17), (11111, 29, 32)])
def test_vectorized_outcomes_match_scalar_independent_meter(site: int, i: int, number: int) -> None:
    req = data.request(site, i)
    pair = data.batched(req, site, i, number)
    np.testing.assert_array_equal(pair, data.draw(req, site, i, number))
    np.testing.assert_array_equal(pair[0, :, 0], pair[1, :, 0])
    assert np.any(pair[0, ..., 4] != pair[1, ..., 4])
    for panel in pair:
        check_conservation(req, panel.swapaxes(0, 1))
        for path in panel:
            np.testing.assert_array_equal(path[..., 3], pair[0, 0, ..., 3])
    with pytest.raises(ValueError, match="separate"):
        data.batched(req, site, i, 0)


def test_warmup_factual_isolation_and_integrity(tmp_path: Path) -> None:
    site = data.SITES.start
    data.generate(tmp_path, site, 0)
    observed, truth = data.read(tmp_path, site, 0, "control")
    assert observed.shape == (1, 1, 16, 3, 8) and truth.shape[0] == 0
    i = data.WARM
    req = data.request(site, i)
    data.generate(tmp_path, site, i)
    file = tmp_path / f"{site}-{i}.npz"
    before = file.stat().st_mtime_ns
    data.generate(tmp_path, site, i)
    assert file.stat().st_mtime_ns == before
    observed, truth = data.read(tmp_path, site, i, "control")
    np.testing.assert_array_equal(observed[0], data.draw(req, site, i, 0)[0])
    assert truth.shape == (32, len(plans(req)), 16, 3, 8)
    assert not any(np.array_equal(observed[0, 0], p) for p in truth[:, 0])
    # A damaged scoring payload must never be used to construct factual history.
    with np.load(file, allow_pickle=False) as stored:
        arrays = dict(stored)
    arrays["control_truth"][0, 0, 0, 0, 0] += 1
    np.savez(file, **arrays)
    np.testing.assert_array_equal(observed, data.factual(tmp_path, site, i, "control"))
    with pytest.raises(ValueError, match="invalid"):
        data.read(tmp_path, site, i, "control")
