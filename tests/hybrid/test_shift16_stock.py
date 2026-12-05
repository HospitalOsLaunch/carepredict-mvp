"""Parity, conservation and uncertainty limits of aggregate stock reconstruction."""

import numpy as np
import pytest

from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import common_tape, heads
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


def test_known_release_is_a_lower_bound_for_reassignment() -> None:
    from datetime import timedelta

    from hospitalos.latent_world.scenario_contract import ScenarioRequest

    raw = request(SMOKE).model_dump()
    at = raw["origin"]["at"]
    t = raw["bed_turnover"]
    active, waiting = t["jobs"][0], t["jobs"][3]
    active.update(started_at=at, expected_ready_at=at + timedelta(minutes=29))
    t.update(teams=1, jobs=[active, waiting])
    t["service_minutes"][waiting["unit_id"]] = 40.0
    req = ScenarioRequest.model_validate(raw)
    stock = Stocks(Replay(req, Policy(GraphWorld(), heads())))
    w = (-1, 0.0, 0.0)
    prefix = np.zeros((1, 3, 8))
    u = stock.units.index(waiting["unit_id"])
    prefix[0, u, 6] = 1
    state = stock._reconstruct(prefix, w)
    assert state == ((), ((69.0, u),))
    state, counts = stock._transition(state, w, 1, 0, 0, 0)
    assert counts[u] == 1
    assert stock._transition(state, w, 2, 0, 0, 0)[1][u] == 0

    active["expected_ready_at"] = at + timedelta(minutes=45)
    req = ScenarioRequest.model_validate(raw)
    stock = Stocks(Replay(req, Policy(GraphWorld(), heads())))
    with pytest.raises(ValueError, match="known team release"):
        stock._reconstruct(prefix, w)
    prefix[0, stock.units.index(active["unit_id"]), 6] = 1
    prefix[0, u, 6] = 0
    with pytest.raises(ValueError, match="No team"):
        stock._reconstruct(prefix, w)


def test_every_consistent_prefix_recovers_the_exact_calendar(stock: Stocks) -> None:
    rng = np.random.default_rng(720)
    for w in ((-1, 0.0, 0.0), (2, 30.0, 120.0)):
        prefix = np.zeros((16, 3, 8))
        state = stock.initial
        for h in range(16):
            exits = rng.binomial(2, 0.18, 3).tolist()
            state, blocked = stock._transition(state, w, h, *exits)
            prefix[h, :, 5] = exits
            prefix[h, :, 6] = blocked
            assert stock._reconstruct(prefix[: h + 1], w) == state


def test_restart_continuity_across_development_origins() -> None:
    from scripts.shift16_world import TEST

    w = (-1, 0.0, 0.0)
    for site in TEST:
        req = request(site)
        stock = Stocks.from_tape(req, Policy(GraphWorld(), heads()), common_tape(req, heads()))
        state, blocked = stock._transition(stock.initial, w, 0, 0, 0, 0)
        prefix = np.zeros((1, 3, 8))
        prefix[0, :, 6] = blocked
        assert stock._reconstruct(prefix, w) == state
