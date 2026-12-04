from datetime import timedelta

import numpy as np
import pytest
from pydantic import ValidationError

from hospitalos.latent_world.scenarios import Array
from scripts.shift15_bank import key
from scripts.shift15_experiment import run
from scripts.shift15_menu import menu, root, start
from scripts.shift15_policy import Planner
from scripts.shift15_replay import Journal, Reading, Review, Stock, replay
from scripts.shift15_world import SMOKE, request


@pytest.fixture(scope="module")
def fixture() -> tuple[Planner, Array, int]:
    req = request(SMOKE)
    plans = menu(req)
    j = next(i for i, p in enumerate(plans) if start(req, p) == 1 and root(plans, p) == 0)
    paths = np.zeros((3, 32, len(plans), 16, 3, 8))
    paths[..., 0] = 2
    # First half of draws visibly differ, and only those benefit from a delayed loan.
    paths[:, :16, :, 0, :, 0] = 5
    paths[:, :16, j, 1:, 0, 0] = 1
    paths[:, 16:, j, 1:, 0, 0] = 3
    # A tempting immediate loan backfires under reversal.
    i = next(i for i, p in enumerate(plans) if start(req, p) == 0 and root(plans, p) == 0)
    paths[:2, :, i, 1:, 0, 0] = 0
    paths[2, :, i, 1:, 0, 0] = 4
    return Planner(req, paths), paths, j


def test_worst_regime_and_observations(fixture: tuple[Planner, Array, int]) -> None:
    p, x, j = fixture
    assert p.review("nominal", 8, 0, 0, None)["index"] != 0
    assert p.review("robust", 8, 0, 0, None)["index"] == 0
    a = run(p, x[0, 0], 8, "adaptive")
    assert (a["initial"], a["final"], a["changed_at"]) == (0, j, 1)
    assert a["trace"][2]["reason"] == "committed"
    assert a["delta"] == [-195, 0, 0]
    assert run(p, x[0, 16], 8, "adaptive")["final"] == 0
    assert run(p, x[0, 0], 8, "blind")["final"] == 0
    assert run(p, x[0, 16], 8, "blind_first")["final"] == j
    assert run(p, x[0, 0], 8, "blind_last")["final"] == 0
    # Change the unobserved suffix for every branch without altering the past.
    other = x[0, 0].copy()
    other[:, 1:, :, 0] = 9
    b = run(p, other, 8, "adaptive")
    assert b["trace"] == a["trace"] and b["delta"] != a["delta"]


def test_missing_and_holds(fixture: tuple[Planner, Array, int]) -> None:
    p, _, j = fixture
    for prefix in (None, np.zeros((2, 3, 4)), np.full((1, 3, 4), np.nan)):
        assert p.review("adaptive", 8, 1, 0, prefix)["reason"] == "missing"
    held = p.review("adaptive", 8, 2, j, None, suspended=True)
    assert held["index"] == j and held["loss"] is None
    with pytest.raises(ValueError):
        p.review("adaptive", 8, 1, j, None)


def test_prefix_guard(fixture: tuple[Planner, Array, int]) -> None:
    p, x, j = fixture
    bad = x[0, 0].copy()
    bad[j, 0, 0, 0] += 1
    with pytest.raises(ValueError, match="past"):
        run(p, bad, 8, "adaptive")


def journal(p: Planner) -> Journal:
    req = request(SMOKE)
    at = req.origin.at
    later = at + timedelta(minutes=30)
    reading = Reading(
        ended_at=later,
        received_at=later,
        units={u: Stock(waiting=5, occupied=0, backlog_minutes=0.0, blocked=0) for u in p.units},
    )
    return Journal(
        site=SMOKE,
        origin_key=key(req, p.plans),
        bank_sha256="fixture",
        horizon="H4",
        reviews=[
            Review(at=at, suspended=False, alerts=["U2"], receipts=[]),
            Review(at=later, suspended=False, alerts=[], receipts=[reading]),
        ],
    )


def test_external_hold_and_history(fixture: tuple[Planner, Array, int]) -> None:
    p, _, j = fixture
    log = Journal.model_validate_json(journal(p).model_dump_json())
    decision = replay(p, log)["trace"][-1]
    assert decision["index"] == j and "U2" in decision["cumulative_alerts"]
    log.reviews[1].suspended = True
    held = replay(p, log)["trace"][-1]
    assert held["index"] == 0 and held["success"] is None
    log.reviews[1].receipts[0].received_at += timedelta(seconds=1)
    with pytest.raises(ValueError, match="receipt"):
        replay(p, log)


def test_late_data_does_not_rewrite_choice(fixture: tuple[Planner, Array, int]) -> None:
    p, _, _ = fixture
    log = journal(p)
    second = log.reviews[1]
    late = second.receipts.pop()
    original = replay(p, log)["trace"]
    assert original[-1]["reason"] == "missing"
    late.received_at += timedelta(minutes=30)
    recent = late.model_copy(update={"ended_at": late.received_at})
    log.reviews.append(
        Review(at=late.received_at, suspended=False, alerts=[], receipts=[late, recent])
    )
    trace = replay(p, log)["trace"]
    assert trace[:2] == original and trace[-1]["reason"] != "missing"
    log.reviews[-1].receipts.append(late)
    with pytest.raises(ValueError, match="receipt"):
        replay(p, log)


def test_required_hold_and_site_binding(fixture: tuple[Planner, Array, int]) -> None:
    p, _, _ = fixture
    log = journal(p)
    log.origin_key = "other"
    with pytest.raises(ValueError, match="origin"):
        replay(p, log)
    with pytest.raises(ValidationError):
        Review.model_validate({"at": request(SMOKE).origin.at, "alerts": [], "receipts": []})


@pytest.mark.parametrize(
    ("ongoing", "alternative", "expected"),
    [(120, 60, False), (-120, -60, False), (-120, -180, True)],
)
def test_later_loan_must_beat_both_references(
    fixture: tuple[Planner, Array, int], ongoing: int, alternative: int, expected: bool
) -> None:
    from copy import copy

    original, _, _ = fixture
    p = copy(original)
    req = request(SMOKE)
    current = next(
        i for i, b in enumerate(p.plans) if b.priority and not b.moves and not b.cleaning
    )
    later = next(
        i for i, b in enumerate(p.plans) if start(req, b) == 1 and root(p.plans, b) == current
    )
    table = np.zeros_like(p.cost[8])
    table[:, :, current, 0] = ongoing
    table[:, :, later, 0] = alternative
    p.cost = {8: table}
    step = p.review("adaptive", 8, 1, current, np.zeros((1, 3, 4)))
    assert step["index"] == (later if expected else current)


def test_suspension_at_origin_cannot_issue_a_plan(fixture: tuple[Planner, Array, int]) -> None:
    p, _, _ = fixture
    decision = p.review("nominal", 8, 0, 0, None, suspended=True)
    assert decision["index"] == 0 and decision["reason"] == "suspended"
    assert decision["candidate"] is None and "regimes" not in decision
