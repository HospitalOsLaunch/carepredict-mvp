from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import torch
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.shift15_paths import forecast
from scripts.shift16_menu import Menu
from scripts.shift16_sim import Simulator, _admit
from scripts.shift16_world import SMOKE, request, truth


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(1615)
        linear = Residual("linear")
        torch.nn.init.normal_(linear.out.weight, std=0.22)
        torch.nn.init.constant_(linear.out.bias, 0.075)
        return Models(
            Bundle(GraphWorld(), heads(), {"linear": linear}, datetime(2026, 9, 1, tzinfo=UTC)),
            "fixture",
        )


@pytest.fixture(scope="module")
def simulator(models: Models) -> Simulator:
    return Simulator(request(SMOKE), models)


def test_inverse_matches_reference_including_tails() -> None:
    rng = np.random.default_rng(131)
    n = rng.integers(0, 50, size=5000).astype(float)
    p = np.r_[np.zeros(100), np.ones(100), rng.random(4800)]
    u = rng.random(len(n))
    np.testing.assert_array_equal(_admit(u, n, p), binom.ppf(u, n, p))


def test_origin_matches_prior_model(simulator: Simulator, models: Models) -> None:
    req = request(SMOKE)
    menu = Menu(req)
    root = next(p for p in menu.roots if p.priority and p.cleaning)
    late = menu.options(root, 5, False)[1]
    plans = [menu.base[0], root, late]
    x = simulator.paths(plans, np.empty((0, 3, 8)))
    expected = forecast(req, models, plans)
    np.testing.assert_array_equal(x, expected)
    np.testing.assert_array_equal(x[:, :, 1, :5], x[:, :, 2, :5])
    y = simulator.paths([late, root], np.empty((0, 3, 8)))
    np.testing.assert_array_equal(y, x[:, :, [2, 1]])


def test_restart_forces_observations_preserves_stocks_and_resamples(simulator: Simulator) -> None:
    req = request(SMOKE)
    menu = Menu(req)
    root = menu.base[0]
    actual = truth(req, SMOKE, [root], 1)[0, 0]
    initial = simulator.paths([root], actual[:0])
    for t in (1, 7, 15):
        plans = menu.options(root, t, True)
        x = simulator.paths(plans, actual[:t])
        np.testing.assert_array_equal(
            x[:, :, :, :t], np.broadcast_to(actual[:t], x[:, :, :, :t].shape)
        )
        check_conservation(req, x.transpose(3, 0, 1, 2, 4, 5).reshape(16, -1, 3, 8))
        assert np.any(x[0, :, 0, t:, 0, 3] != initial[0, :, 0, t:, 0, 3])
        y = simulator.paths(plans[::-1], actual[:t])
        np.testing.assert_array_equal(x, y[:, :, ::-1])


def test_work_and_lagged_messages_change_when_observations_change(simulator: Simulator) -> None:
    req = request(SMOKE)
    root = Menu(req).base[0]
    obs = truth(req, SMOKE, [root], 2)[0, 0, :4].copy()
    x = simulator.paths([root], obs)
    # Only change an older nursing reading. The physical branch has no memory
    # of it. Signed corrections reconstruct lagged inputs from this very prefix.
    shifted = obs.copy()
    shifted[1, :, 2] += 8000
    y = simulator.paths([root], shifted)
    np.testing.assert_array_equal(x[1, :, :, 4:], y[1, :, :, 4:])
    assert np.any(x[0, :, :, 4:] != y[0, :, :, 4:])
    obs[-1, :, 2] += 10000
    z = simulator.paths([root], obs)
    assert np.any(x[1, :, :, 4:] != z[1, :, :, 4:])


def test_invalid_history_or_retroactive_plan_rejected(simulator: Simulator, models: Models) -> None:
    req = request(SMOKE)
    menu = Menu(req)
    root = menu.base[0]
    obs = truth(req, SMOKE, [root], 3)[0, 0, :4].copy()
    with pytest.raises(ValueError, match="priority"):
        simulator.paths([root, menu.roots[1]], obs)
    with pytest.raises(ValueError, match="earlier"):
        simulator.paths([root, menu.options(root, 2, True)[1]], obs)
    obs[0, 0, 0] += 1
    with pytest.raises(ValueError, match="stocks"):
        simulator.paths([root], obs)
    with pytest.raises(ValueError, match="Unavailable"):
        Simulator(
            req,
            Models(
                replace(models.bundle, available_at=req.origin.at + timedelta(seconds=1)), "future"
            ),
        )


def test_restart_after_first_short_loan_retains_history_and_priorities(
    simulator: Simulator,
) -> None:
    req = request(SMOKE)
    menu = Menu(req)
    first = next(
        p
        for p in menu.options(menu.base[0], 0, True)
        if p.priority
        and p.cleaning
        and p.moves
        and p.moves[0].end_min == 60
        and p.moves[0].fte == 0.5
    )
    options = menu.options(first, 3, True)
    assert any(len(p.moves) == 2 for p in options)
    prefix = truth(req, SMOKE, [first], 5)[1, 0, :3]
    x = simulator.paths(options, prefix)
    np.testing.assert_array_equal(x[:, :, :, :3], np.broadcast_to(prefix, x[:, :, :, :3].shape))
    check_conservation(req, x.transpose(3, 0, 1, 2, 4, 5).reshape(16, -1, 3, 8))
    erased = replace(first, moves=())
    with pytest.raises(ValueError, match="earlier"):
        simulator.paths([first, erased], prefix)


def test_final_observed_state_and_fixed_tape_are_independent_of_intervening_calls(
    simulator: Simulator,
) -> None:
    req = request(SMOKE)
    menu = Menu(req)
    plans = menu.options(menu.base[0], 10, True)
    a, b = (truth(req, SMOKE, [plans[0]], i)[2, 0, :10] for i in (2, 4))
    initial = simulator.paths(plans, a)
    simulator.paths(plans, b)
    np.testing.assert_array_equal(simulator.paths(plans, a), initial)
