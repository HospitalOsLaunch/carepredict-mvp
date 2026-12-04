"""Parity, conservation and uncertainty limits of aggregate stock reconstruction."""

import numpy as np
import pytest

from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from hospitalos.latent_world.turnover import TurnoverPaths
from scripts.latent_residual_fit import Policy
from scripts.latent_resource_training_data import Plan
from scripts.regime_replay import Replay
from scripts.shift16_stock import Stocks
from scripts.shift16_world import SMOKE, request, truth


@pytest.fixture(scope="module")
def stock() -> Stocks:
    req = request(SMOKE)
    return Stocks(Replay(req, Policy(GraphWorld(), heads())))


def test_empty_prefix_matches_original_census_and_team_queues(stock: Stocks) -> None:
    req = stock.req
    turnover = req.bed_turnover
    assert turnover is not None
    assert isinstance(stock.runner, Replay)
    plans = stock.runner.menu
    tape = stock.runner.tape
    old, cohorts, advance = stock.restart(plans, np.empty((0, 3, 8)), tape)
    assert cohorts.shape == (0, 3)
    for j, p in enumerate(plans):
        np.testing.assert_array_equal(
            old[:, :, j], tape.census.by_unit(req, (), stock.runner.allocations[p.priority])
        )
    # Distinct exits eventually split trajectories that shared the same past.
    oracle = [TurnoverPaths(turnover, stock.units, 3 * req.samples, p.cleaning, 0) for p in plans]
    rng = np.random.default_rng(63)
    for h in range(16):
        exits = rng.binomial(2, 0.2, (3, req.samples, len(plans), 3)).astype(float)
        blocked = advance(h, exits)
        for j, q in enumerate(oracle):
            expected = q.advance((h + 1) * 30, exits[:, :, j].reshape(-1, 3))
            np.testing.assert_array_equal(blocked[:, :, j].reshape(-1, 3), expected)


def test_restart_reconciles_aggregates_and_does_not_reemit_exits(stock: Stocks) -> None:
    req = request(SMOKE)
    plans = [Plan("no_op")]
    world = truth(req, SMOKE, plans, 0)
    tape = stock.runner.tape
    for path in world[:, 0]:
        previous = set(stock.stays)
        for tick in range(1, 16):
            prefix = path[:tick].copy()
            live, cohorts = stock._survivors(prefix)
            assert live <= previous
            previous = live
            census = np.bincount([stock.stays[k] for k in live], minlength=3)
            np.testing.assert_array_equal(census + cohorts.sum(0), prefix[-1, :, 1])
            old, recovered, _ = stock.restart(plans, prefix, tape)
            np.testing.assert_array_equal(recovered, cohorts)
            assert not old[:tick].any()
            assert np.all(old.sum(0) <= census)
            waiting, active = stock._reconstruct(prefix, (-1, 0.0, 0.0))
            assert len(active) <= stock.teams
            assert all(t > tick * 30 for t, _ in active)
            blocked = np.bincount([u for _, u in waiting + active], minlength=3)
            np.testing.assert_array_equal(blocked, prefix[-1, :, 6])


def test_aggregate_restart_still_respects_booking_floors(stock: Stocks) -> None:
    live = frozenset(stock.floor)
    for tick in (1, 7):
        booked = stock._bookings(tick, None, live)
        assert set(booked) == live
        for k, minutes in booked.items():
            assert np.all(minutes >= max(30 * tick, stock.floor[k]))


def test_no_revision_changes_existing_priorities(stock: Stocks) -> None:
    plans = [Plan("no_op"), Plan("other", priority="U0")]
    with pytest.raises(ValueError, match="unchanged"):
        stock.restart(plans, np.zeros((1, 3, 8)), stock.runner.tape)


def test_impossible_dirty_or_census_history_refused(stock: Stocks) -> None:
    x = np.zeros((1, 3, 8))
    with pytest.raises(ValueError, match="survivors"):
        stock._survivors(x)
    x[:, :, 6] = 999
    with pytest.raises(ValueError, match="dirty"):
        stock._reconstruct(x, (-1, 0.0, 0.0))


def test_conditional_only_tape_avoids_unneeded_origin_calendar(stock: Stocks) -> None:
    runner = stock.runner
    lite = Stocks.from_tape(runner.req, runner.physical, runner.tape)
    plans = [Plan("no_op")]
    with pytest.raises(ValueError, match="calendar"):
        lite.restart(plans, np.empty((0, 3, 8)), runner.tape)
    prefix = truth(request(SMOKE), SMOKE, plans, 1)[1, 0, :6]
    a, b, _ = lite.restart(plans, prefix, runner.tape)
    x, y, _ = stock.restart(plans, prefix, runner.tape)
    np.testing.assert_array_equal(a, x)
    np.testing.assert_array_equal(b, y)
