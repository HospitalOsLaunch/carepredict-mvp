"""Checks on paired synthetic mixture forecasts, including exact discrete examples."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import heads, simulate, wait_by_unit
from scripts.intrashift_mixture import Component, Mixture, quantiles
from scripts.latent_regime import Models
from scripts.latent_regime_data import request
from scripts.latent_residual_fit import Bundle
from scripts.regime_replay import Replay

OFF = [1, 0, 0, 0, 0, 0, 0]
ON = [0, 0, 0, 0, 1, 0, 0]


def fixture() -> tuple[ScenarioRequest, Models]:
    req = request(11100, 6).model_copy(update={"samples": 8})
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(512)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        for net in nets.values():
            torch.nn.init.normal_(net.out.weight, std=0.5)
        bundle = Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC))
    return req, Models(bundle, "test")


def test_one_hot_physical_matches_full_engine_and_both_networks_match_replay() -> None:
    req, models = fixture()
    mix = Mixture(req, models)
    runner = Replay(req, models.physical())
    runner.verify(models.physical())
    for model in ("graph", "linear"):
        policy = models.policy(req, "graph" if model == "graph" else "linear", 2, "test")
        for weights, reference in ((OFF, models.physical()), (ON, policy)):
            expected = runner.forecast(reference)
            for h, r in runner.horizons.items():
                result = mix.predict(weights, model, h)
                json.dumps(result, allow_nan=False)
                assert result["recommendation_status"] == "comparison_only"
                assert result["selected_plan"] == result["fallback"] == "no_op"
                assert all(result[k] == v for k, v in mix.compact(weights, model, h).items())
                assert sum(result["probability_best"]) == pytest.approx(1)
                for k in ("plans", "unit_ids", "flagged", "pareto", "predicted_by_unit"):
                    assert result[k] == expected[h][k]
                np.testing.assert_allclose(
                    [wait_by_unit(r, y) for y in np.asarray(result["mean"])],
                    expected[h]["predicted_by_unit"],
                )
                np.testing.assert_allclose(result["total_variance_between_scales"], 0, atol=1e-18)
                assert result["probability_any_unit_worse"][0] == 0


def test_mixture_averages_paths_not_scales_and_reuses_both_horizons() -> None:
    req, models = fixture()
    mix = Mixture(req, models)
    with patch("scripts.intrashift_mixture.simulate", wraps=simulate) as call:
        mixed = mix.predict([0.5, 0, 0, 0, 0.5, 0, 0])
        short = mix.predict([0.5, 0, 0, 0, 0.5, 0, 0], horizon="H4")
        a = mix.predict(OFF, "linear")  # Zero-scale component shared between models.
        b = mix.predict(ON)
        assert call.call_count == 2 * len(mixed["plans"])
    for key in ("mean", "probability_worse", "probability_best", "expected_total"):
        np.testing.assert_allclose(mixed[key], (np.array(a[key]) + np.array(b[key])) / 2)
    np.testing.assert_array_equal(np.asarray(mixed["mean"])[:, :8], short["mean"])
    middle = mix.predict([0, 0, 1, 0, 0, 0, 0])
    assert not np.allclose(mixed["mean"], middle["mean"])
    between = ((np.asarray(a["expected_total"]) - b["expected_total"]) / 2) ** 2
    assert between.max() > 0
    within = (np.square(a["total_sd"]) + np.square(b["total_sd"])) / 2
    np.testing.assert_allclose(mixed["total_variance_between_scales"], between)
    np.testing.assert_allclose(np.square(mixed["total_sd"]), within + between)


def test_weighted_ties_paired_exceedance_and_rare_risk() -> None:
    req, models = fixture()
    mix = Mixture(req, models)
    n = len(mix.compact(OFF)["plans"])

    def component(kind: str, scale: float) -> Component:
        # Identical high/low exogenous demand across plans. First challenger
        # always improves by 10 except under the rare positive scale, when it
        # loses 20. Others tie with maintenance in both draws and both scales.
        waits = np.zeros((2, n, 3))
        waits[:, :, 0] = np.array([50, 500])[:, None]
        waits[:, 1, 0] += 20 if scale else -10
        return Component(np.zeros((n, 16, 3, 8)), {"H8": waits})

    with patch.object(mix, "_component", side_effect=component):
        d = mix.predict([0.75, 0.25, 0, 0, 0, 0, 0])
        assert d["choice"] == d["plans"][1] and d["restricted_choice"] == "no_op"
        assert d["probability_best"][1] == 0.75
        assert d["probability_best"][0] == pytest.approx(0.25 / (n - 1))
        assert d["mean_change_by_unit"][1][0] == -2.5
        assert d["probability_above_limit"][1][0] == 0.25
        assert d["total_p10"][1] == 40 and d["total_p90"][1] == 520
        assert d["total_change_p10"][1] == -10 and d["total_change_p90"][1] == 20
        # Sampling posterior scales only eight times could entirely miss this loss.
        rare = mix.predict([1 - 1e-15, 1e-15, 0, 0, 0, 0, 0])
        assert rare["flagged"][1] and rare["probability_worse"][1][0] == 1e-15
        assert not mix.predict(OFF)["flagged"][1]


def test_discrete_quantiles_include_boundary_and_do_not_interpolate() -> None:
    samples = np.arange(1, 11, dtype=float).reshape(1, 10, 1)
    np.testing.assert_array_equal(quantiles(samples, np.ones(1))[:, 0], [1, 5, 9])
    pair = np.array([[0.0], [10.0]])
    np.testing.assert_array_equal(quantiles(pair, np.array([0.9, 0.1])), [0, 0, 0])
    np.testing.assert_array_equal(quantiles(pair, np.array([0.9 - 1e-15, 0.1 + 1e-15])), [0, 0, 10])


def test_bad_weights_model_horizon_time_and_snapshot_isolation() -> None:
    req, models = fixture()
    future = replace(models.bundle, available_at=req.origin.at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="unavailable"):
        Mixture(req, replace(models, bundle=future))
    mix = Mixture(req, models)
    for weights in (
        [],
        [1] * 7,
        [0] * 7,
        [2, -1, 0, 0, 0, 0, 0],
        [True, *OFF[1:]],
        [np.nan, *OFF[1:]],
        [np.inf, *OFF[1:]],
    ):
        with pytest.raises(ValueError):
            mix.compact(weights)
    with pytest.raises(ValueError):
        mix.predict(OFF, "unknown")
    with pytest.raises(ValueError):
        mix.predict(OFF, "graph", "H12")

    reference = Mixture(req, models).predict(ON)
    old = mix.compact(OFF)
    old["plans"].clear()
    with torch.no_grad():
        models.bundle.nets["graph-510"].out.bias.add_(20)
    assert mix.predict(ON) == reference
    assert Mixture(req, models).predict(ON)["mean"] != reference["mean"]
    other = request(11101, 6).model_copy(update={"samples": 8})
    assert Mixture(other, models).predict(ON)["site"] != reference["site"]
