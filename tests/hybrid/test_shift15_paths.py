"""Independent parity checks on the complete physical paths of a small menu."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, common_tape, heads, simulate
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.latent_resource_training_data import Plan
from scripts.shift15_menu import menu, root, start
from scripts.shift15_paths import SIGNS, check_prefix, forecast
from scripts.shift15_world import SMOKE, request


@pytest.fixture(scope="module")
def req() -> ScenarioRequest:
    return request(SMOKE, samples=8)


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(515)
        linear = Residual("linear")
        torch.nn.init.normal_(linear.out.weight, std=0.2)
        torch.nn.init.constant_(linear.out.bias, 0.8)
        bundle = Bundle(GraphWorld(), heads(), {"linear": linear}, datetime(2026, 9, 1, tzinfo=UTC))
        return Models(bundle, "fixture")


@pytest.fixture(scope="module")
def branches(req: ScenarioRequest) -> list[Plan]:
    options = menu(req)
    late = next(p for p in options if p.priority and p.cleaning and start(req, p) == 5)
    return [options[0], options[root(options, late)], late]


@pytest.fixture(scope="module")
def paths(req: ScenarioRequest, models: Models, branches: list[Plan]) -> Array:
    before = req.model_dump_json()
    result = forecast(req, models, branches)
    assert req.model_dump_json() == before
    return result


def test_full_paths_match_physical_linear_and_negated_linear_heads(
    req: ScenarioRequest, models: Models, branches: list[Plan], paths: Array
) -> None:
    # Negating the output weights and bias implements an independent reference
    # because tanh and the final symmetric clipping function are both odd.
    inverted = deepcopy(models)
    net = inverted.bundle.nets["linear"]
    with torch.no_grad():
        net.out.weight.neg_()
        net.out.bias.neg_()
    r = req.model_copy(update={"flow_readout": "no_latent"})
    tape = common_tape(r, models.bundle.weights)
    policies = (
        models.policy(r, "linear", 1.0, "positive"),
        models.physical(),
        inverted.policy(r, "linear", 1.0, "negative"),
    )
    assert SIGNS == (1.0, 0.0, -1.0)
    assert paths.shape == (3, 8, 3, 16, 3, 8)
    for s, policy in enumerate(policies):
        for j, p in enumerate(branches):
            path = simulate(
                r,
                policy.base,
                p.moves,
                policy.weights,
                tape,
                p.cleaning,
                allocation=tape.census.dispatch(r, (), p.priority),
                correction=policy.correction,
            )
            np.testing.assert_array_equal(paths[s, :, j], path.swapaxes(0, 1))
            np.testing.assert_array_equal(paths[s, :, j, ..., 3], paths[0, :, 0, ..., 3])
    assert np.any(paths[0, ..., 4] != paths[1, ..., 4])
    assert np.any(paths[2, ..., 4] != paths[1, ..., 4])


def test_no_anticipation_even_in_single_draw_and_last_preloan_cell(
    branches: list[Plan], paths: Array
) -> None:
    np.testing.assert_array_equal(paths[:, :, 1, :5], paths[:, :, 2, :5])
    assert np.any(paths[:, :, 1, 5:] != paths[:, :, 2, 5:])
    broken = paths.copy()
    broken[-1, -1, 2, 4, -1, -1] += 1
    with pytest.raises(ValueError, match="prefix"):
        check_prefix(branches, broken)


def test_reordering_branches_preserves_draws(
    req: ScenarioRequest, models: Models, branches: list[Plan], paths: Array
) -> None:
    changed = forecast(req, models, [branches[0], branches[2], branches[1]])
    np.testing.assert_array_equal(changed, paths[:, :, [0, 2, 1]])


def test_unavailable_weights_missing_root_and_unproposed_loan_rejected(
    req: ScenarioRequest, models: Models, branches: list[Plan]
) -> None:
    later = replace(models.bundle, available_at=req.origin.at + timedelta(microseconds=1))
    with pytest.raises(ValueError, match="Unavailable"):
        forecast(req, Models(later, "future"), branches)
    with pytest.raises(ValueError, match="matching"):
        forecast(req, models, [branches[0], branches[2]])
    changed = replace(branches[2], moves=(branches[2].moves[0].model_copy(update={"fte": 100}),))
    with pytest.raises(ValueError, match="feasible"):
        forecast(req, models, [*branches[:2], changed])
    with pytest.raises(ValueError, match="distinct"):
        forecast(req, models, branches + branches)
