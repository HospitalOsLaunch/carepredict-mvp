"""MAIN-H4-08 mechanics on development data only."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import torch
from scipy.stats import poisson  # type: ignore[import-untyped]

from hospitalos.latent_world.learning import encode_blob
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from scripts.latent_bed_turnover_data import eight_hours
from scripts.latent_flow_benchmark import meter
from scripts.latent_pretraining import (
    GRAPH,
    HEADS,
    VERSION,
    Protocol,
    build,
    dump,
    load_pair,
    objective,
    operational_pairs,
    paired,
    predict,
    train,
)
from scripts.latent_pretraining_checks import labels, score
from scripts.latent_pretraining_data import DEV, TRAIN, request, truth
from scripts.latent_ward_stream import simulate_site


def test_disjoint_development_and_no_overwrite(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Protocol(select=(8100,))
    with pytest.raises(ValueError):
        Protocol(diagnose=())
    with pytest.raises(ValueError):
        Protocol(contrast=float("nan"))
    with pytest.raises(ValueError):
        operational_pairs(DEV, 1)
    with pytest.raises(ValueError):
        request(TRAIN.start, False)
    with pytest.raises(FileExistsError):
        build(tmp_path, Protocol())


def test_dose_changes_state_but_preserves_all_arrival_innovations() -> None:
    with patch.object(poisson, "ppf", wraps=poisson.ppf) as draws:
        a = simulate_site(8100, 16, stream=11, dose=1.0, paired_arrivals=True)
        first = draws.call_args_list.copy()
        draws.reset_mock()
        b = simulate_site(8100, 16, stream=11, dose=0.0, paired_arrivals=True)
        assert len(first) == 28
        for x, y in zip(first, draws.call_args_list, strict=True):
            np.testing.assert_array_equal(x.args[0], y.args[0])
        assert any(
            not np.array_equal(x.args[1], y.args[1])
            for x, y in zip(first, draws.call_args_list, strict=True)
        )
    np.testing.assert_array_equal(a.history, b.history)
    np.testing.assert_array_equal(a.inherited, b.inherited)
    assert np.any(a.inherited) and np.any(a.target != b.target)


def test_contrast_penalizes_opposite_errors_and_preserves_confirmed_moves() -> None:
    z = torch.zeros(1, 3)
    assert objective(z, z, z, z, 1) == 0
    assert objective(z + 1, z - 1, z, z, 1) > objective(z + 1, z + 1, z, z, 1)
    assert objective(z + 1, z - 1, z, z, 0) == objective(z + 1, z + 1, z, z, 0)
    data = paired((8100,), 16, 11)
    net = GraphWorld()
    _, control = predict(net, data.x)
    from hospitalos.latent_world.learning import BOUNDS

    expected = net(*data.x[:4], torch.zeros_like(data.x[4]), data.x[5], BOUNDS)
    torch.testing.assert_close(control, expected)


def test_mixed_training_is_repeatable_and_uses_both_node_counts() -> None:
    ward = paired((8100,), 8, 11)
    local = operational_pairs(range(8500, 8501), 2)
    assert ward.factual.shape == (8, 8, 4, 3)
    assert local.factual.shape == (2, 8, 2, 3)
    val = paired((8200,), 8, 15)
    other = operational_pairs(range(8700, 8701), 1)
    with torch.random.fork_rng(devices=[]):
        a, i = train(Protocol(updates=4), ward, val, local, other)
        b, j = train(Protocol(updates=4), ward, val, local, other)
        c, _ = train(Protocol(updates=4, contrast=0), ward, val, local, other)
    assert i == j == 4
    assert all(torch.equal(v, b.state_dict()[k]) for k, v in a.state_dict().items())
    assert any(not torch.equal(v, c.state_dict()[k]) for k, v in a.state_dict().items())


def test_joint_meter_preserves_unaffected_stays_and_rejects_partial_truth() -> None:
    site = DEV.start
    req = request(site, False)
    assert req.delay_learning and req.resource_learning
    booked = {b.stay_id for b in req.departure_bookings}
    others = [s.id not in booked for s in req.stays]
    changed = False
    for seed in range(10):
        a, first = truth(req, site, seed, None)
        b, second = truth(req, site, seed, "U1")
        np.testing.assert_array_equal(first[others], second[others])
        np.testing.assert_array_equal(a[..., 3], b[..., 3])
        changed |= bool(np.any(first != second))
    assert changed
    with pytest.raises(ValueError, match="one realized departure"):
        meter(req, (), 10, realized_hours={})


def test_both_horizons_score_the_same_outcomes() -> None:
    req = request(DEV.start, False)
    long = eight_hours(req)
    with pytest.raises(ValueError, match="H8"):
        labels(req, DEV.start)
    outcomes = labels(long, DEV.start)
    net = GraphWorld().eval()
    for r in (req, long):
        row = score(r, DEV.start, net, heads(), outcomes)
        assert row["plans"] == len(req.plans) + 3
        assert 0 <= row["exit_brier_booked"] <= 1
        assert row["estimated_regret_patient_min"] >= 0
        assert np.isfinite(row["mae"]).all()


@pytest.mark.parametrize("changed", [GRAPH, HEADS])
def test_graph_and_readouts_cannot_be_mixed(tmp_path: Path, changed: str) -> None:
    blobs = {GRAPH: encode_blob({"weights": GraphWorld().state_dict()}), HEADS: dump(heads())}
    for name, blob in blobs.items():
        (tmp_path / name).write_bytes(blob)
    (tmp_path / "manifest.json").write_bytes(
        dump(
            {
                "protocol": VERSION,
                "scope": "synthetic_development",
                "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()},
            }
        )
    )
    load_pair(tmp_path)
    (tmp_path / changed).write_bytes(blobs[changed] + b" ")
    with pytest.raises(ValueError, match="manifest"):
        load_pair(tmp_path)
