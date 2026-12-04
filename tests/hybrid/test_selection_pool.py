"""Paired expert selection, temporal provenance and distributional risk."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import heads, wait_by_unit
from scripts.intrashift_data import HALF, observed, origin, probe
from scripts.intrashift_mixture import Mixture
from scripts.intrashift_stream import Stream
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.latent_resource_training_data import plans
from scripts.selection_pool import EXPERTS, FEATURES, SIZE, Pool, View, snapshot


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(513)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        for net in nets.values():
            torch.nn.init.normal_(net.out.weight, std=0.2)
        b = Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC))
        return Models(b, "frozen")


@pytest.fixture(scope="module")
def decision(models: Models) -> tuple[ScenarioRequest, Pool]:
    req = origin(12100, 0)
    path = observed(12100, 0, "always_on")
    query = probe(12100, 8, path[:8]).model_copy(update={"samples": 8})
    with closing(Stream(":memory:", models)) as stream:
        for j, row in enumerate(path[:8]):
            end = req.origin.at + (j + 1) * HALF
            stream.append(req, "no_op", j, row, end, end)
        expected = snapshot(query, stream)
        # All remaining rows were observed after the forecast.
        for j, row in enumerate(path[8:], start=8):
            end = req.origin.at + (j + 1) * HALF
            stream.append(req, "no_op", j, row, end, end)
        pool = Pool(query, models, stream)
        assert pool.info == expected and not pool.info["cold_start"]
        return query, pool


def test_single_expert_replays_previous_mixture_and_both_horizons(
    decision: tuple[ScenarioRequest, Pool],
    models: Models,
) -> None:
    req, pool = decision
    old = Mixture(req, models)
    for h in ("H4", "H8"):
        view = pool.view(h)
        assert view.effects.shape == (3, len(view.names), len(view.units))
        assert len(view.features) == len(FEATURES)
        assert np.all((view.features >= 0) & (view.features <= 1))
        for i, model in enumerate(EXPERTS):
            p = pool.info[model]["posterior"] if i else [1, 0, 0, 0, 0, 0, 0]
            reference = old.predict(p, model if i else "linear", h)
            actual = view.predict(np.eye(3)[i].tolist(), details=True)
            for key in (
                "plans",
                "unit_ids",
                "choice",
                "pareto",
                "flagged",
                "total_p10",
                "total_p90",
                "mean",
                "predicted_by_unit",
            ):
                assert actual[key] == reference[key]
            assert actual["p_worse"] == reference["probability_worse"]
            np.testing.assert_allclose(view.effects[i], reference["mean_change_by_unit"])
            json.dumps(actual, allow_nan=False)
    short = pool.view("H4").predict([0.2, 0.3, 0.5], details=True)
    long = pool.view("H8").predict([0.2, 0.3, 0.5], details=True)
    np.testing.assert_allclose(short["mean"], np.asarray(long["mean"])[:, :8])
    np.testing.assert_allclose(
        long["predicted_by_unit"], [wait_by_unit(req, y) for y in np.asarray(long["mean"])]
    )
    assert long["selected_plan"] == "no_op" and long["recommendation_status"] == "comparison_only"


def test_exact_joint_gain_local_boundary_and_rare_alert(
    decision: tuple[ScenarioRequest, Pool],
) -> None:
    req, pool = decision
    info = pool.info
    for m in ("linear", "graph"):
        info[m]["posterior"] = [0.5, 0.5, 0, 0, 0, 0, 0]
    n = len(plans(req))
    waits = np.full((SIZE, 2, n, 3), 200.0)
    # Same draws across plans. A large common shock does not change paired gains.
    waits[:, 1] += 1000
    waits[0, :, 1] += np.array([-80, 60, 0])  # succeeds exactly at the local limit
    waits[1, :, 1] += np.array([-100, 61, 0])  # gains globally but fails the local test
    waits[7, :, 1] += np.array([-5, 10, 0])  # fails globally
    waits[1, :, 2, 2] += 1  # rare alert
    view = View(req, info, "H8", waits, np.zeros((SIZE, n, 16, 3, 8)))
    r = view.predict([0, 0.6, 0.4], details=True)
    assert r["component_weights"][0] == 0.5
    assert r["p_success"][1] == 0.5 and r["p_gain"][1] == 0.8 and r["p_loss60"][1] == 0.3
    assert r["p_success"][0] == r["p_gain"][0] == r["p_loss60"][0] == 0
    assert r["gain_p10"][1] == -5 and r["gain_p90"][1] == 39
    assert r["total_p10"][1] == 561 and r["total_p90"][1] == 3580
    assert r["flagged"][1]
    rare = view.predict([1 - 1e-15, 1e-15, 0])
    assert rare["flagged"][2] and rare["p_worse"][2][2] == 5e-16


def test_snapshot_roundtrip_rejects_wrong_request_model_and_damage(
    decision: tuple[ScenarioRequest, Pool],
    models: Models,
    tmp_path: Path,
) -> None:
    req, pool = decision
    path = tmp_path / "snapshot.npz"
    pool.save(path)
    restored = Pool.load(path, req, models.key)
    assert restored.info == pool.info
    for h in ("H4", "H8"):
        a, b = pool.view(h), restored.view(h)
        np.testing.assert_array_equal(a.features, b.features)
        assert a.predict([0.3, 0.6, 0.1], True) == b.predict([0.3, 0.6, 0.1], True)
    for other in (
        req.model_copy(update={"seed": req.seed + 1}),
        req.model_copy(
            update={
                "origin": req.origin.model_copy(update={"at": req.origin.at + timedelta(seconds=1)})
            }
        ),
        req.model_copy(update={"origin": req.origin.model_copy(update={"hospital_id": "other"})}),
    ):
        with pytest.raises(ValueError, match="Stale"):
            Pool.load(path, other, models.key)
    with pytest.raises(ValueError, match="Stale"):
        Pool.load(path, req, "other")
    with np.load(path, allow_pickle=False) as z:
        arrays = dict(z)
    arrays["H4"][0, 0, 0, 0] += 1
    np.savez(path, **arrays)
    with pytest.raises(ValueError, match="corrupted"):
        Pool.load(path, req, models.key)


def test_cold_start_preserves_physical_and_missing_prefix_is_visible(
    decision: tuple[ScenarioRequest, Pool],
    models: Models,
) -> None:
    req, _ = decision
    base = origin(12100, 0)
    path = observed(12100, 0, "always_on")
    with closing(Stream(":memory:", models)) as stream:
        with pytest.raises(ValueError, match="bundle"):
            Pool(req, replace(models, key="different"), stream)
        stream.append(base, "no_op", 1, path[1], req.origin.at, req.origin.at)
        old = Pool(req, models, stream)
        assert old.info["cold_start"] and old.info["graph"]["pending"] == 1
        view = old.view("H8")
        assert view.samples == req.samples
        awkward = [0.31191573853825477, 0.3272489862484895, 0.36083527521325565]
        assert view.predict(awkward) == view.predict([1, 0, 0])
        assert view.features[FEATURES.index("pending_pressure")] > 0
        stream.append(base, "no_op", 0, path[0], req.origin.at, req.origin.at)
        assert snapshot(req, stream) != old.info
        assert old.info["graph"]["intervals"] == 0


def test_invalid_masses_and_horizon_refused(decision: tuple[ScenarioRequest, Pool]) -> None:
    _, pool = decision
    with pytest.raises(ValueError):
        pool.view("H2")
    view = pool.view("H4")
    for weights in (
        [],
        [1, 0],
        [1, 1, 1],
        [0.1, -0.1, 1],
        [True, 0, 0],
        [np.nan, 1, 0],
        [np.inf, 0, 0],
    ):
        with pytest.raises(ValueError):
            view.predict(weights)
