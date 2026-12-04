from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.shift16_cal import fit
from scripts.shift16_experiment import Episode, World, outcome
from scripts.shift16_metrics import risk, summary
from scripts.shift16_policy import BASE, REGIMES, Policy, Row, decision, outlook
from scripts.shift16_replay import Journal, Receipt, Review, Unit, origin_key, replay
from scripts.shift16_second import initial, start
from scripts.shift16_world import request, truth

SITE = 16200


@pytest.fixture(scope="module")
def policy() -> Policy:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(16)
        bundle = Bundle(
            GraphWorld(), heads(), {"linear": Residual("linear")}, datetime(2026, 9, 1, tzinfo=UTC)
        )
        return Policy(request(SITE), Models(bundle, "fixture"))


def empty() -> Row:
    return {"8": {str(t): {"gate": fit([], 8, t), "outlook": fit([], 8, t)} for t in range(8)}}


def test_no_support_or_suspension_preserves_commitments(policy: Policy) -> None:
    current = initial(policy, 2001)
    candidate = policy.menu.options(current, 2, True)[1]
    raw = {
        "success": 1.0,
        "loss": 0.0,
        "prior": 1,
        "tick": 2,
        "end": 8,
        "gain": 30.0,
        "candidate": "next",
        "candidate_id": candidate.name,
    }
    assert decision(raw, current, candidate, None)[0] == candidate
    model = fit([], 8, 2)
    p, step = decision(raw, current, candidate, model)
    assert p == current and step["reason"] == "unsupported"
    p, step = decision(raw, current, candidate, model, hold=True)
    assert p == current and step["candidate_id"] is None and step["success"] is None
    with pytest.raises(ValueError, match="clock"):
        decision(raw, current, candidate, fit([], 8, 1))


def test_locked_outlook_is_exact() -> None:
    model = fit([], 8, 7)
    step: Row = {"tick": 7, "end": 8, "reason": "rejected", "prior": 1, "locked": False}
    assert outlook(step, model)["corrected_loss"] is None
    step["locked"] = True
    assert set(outlook(step, model).values()) == {0.0}


def test_origin_narrow_matches_wide_prefix_and_nearest(policy: Policy) -> None:
    obs = np.empty((0, 3, 8))
    assert policy.nominate("nearest", 8, BASE, obs, 0) == policy.nominate(
        "restart", 8, BASE, obs, 0
    )
    assert policy.nominate("wide", 16, BASE, obs, 0) == policy.nominate(
        "calibrated", 16, BASE, obs, 0
    )
    assert policy.menu.options(BASE, 0, True)[:32] == policy.menu.options(BASE, 0, False)


def test_controls_only_score_an_already_nominated_plan(policy: Policy) -> None:
    w = World(SITE, 11, policy)
    e = Episode(w, 0, 8, "wide")
    p, raw, _ = e.propose()
    assert p is not None
    w.paths[p][0, -1] = 0
    w.paths[p][0, 1:8, :, 0] += 2
    again, forecast, _ = e.propose()
    assert p == again and raw == forecast


def test_second_action_preserves_initial_loan(policy: Policy) -> None:
    w = World(SITE, 2000, policy)
    e = start(w, 0, 8, "wide")
    first = e.current
    assert first.moves[0].fte == 0.5 and first.moves[0].end_min == 60
    assert e.propose()[0] is None
    e.advance(e.propose(), None)
    p, raw, target = e.propose()
    assert p and p.moves[0] == first.moves[0]
    e.advance((p, {**raw, "gain": 1.0, "success": 1.0, "loss": 0.0}, target), None)
    assert e.current == p and e.prior == 2
    assert e.propose()[0] is None
    assert e.terminal(2)["delta"] == target["delta"]


def journal() -> Journal:
    req = request(SITE)
    path = truth(req, SITE, [BASE], 0)[0, 0]
    reviews = []
    for t in range(3):
        at = req.origin.at + timedelta(minutes=30 * t)
        receipts = []
        if t:
            wards = {
                w.id: Unit(
                    waiting=int(v[0]),
                    occupied=int(v[1]),
                    workload=float(v[2]),
                    arrivals=int(v[3]),
                    admitted=int(v[4]),
                    exits=int(v[5]),
                    blocked=int(v[6]),
                    ready=int(v[7]),
                )
                for w, v in zip(req.origin.wards, path[t - 1], strict=True)
            }
            receipts.append(Receipt(ended_at=at, received_at=at, wards=wards))
        reviews.append(
            Review(at=at, suspended=False, alerts=["U1"] if not t else [], receipts=receipts)
        )
    return Journal(
        site=SITE, origin_sha256=origin_key(SITE), maps_sha256="test", end=8, reviews=reviews
    )


def test_late_receipt_restores_prefix_without_rewriting_history(policy: Policy) -> None:
    log = Journal.model_validate_json(journal().model_dump_json())
    normal = replay(policy, empty(), log)
    late = log.reviews[1].receipts.pop()
    late.received_at = log.reviews[2].at
    log.reviews[2].receipts.append(late)
    trace = replay(policy, empty(), log)["trace"]
    assert trace[1]["reason"] == "missing" and trace[1]["outlook"] is None
    assert trace[2] == normal["trace"][2] and "U1" in trace[2]["cumulative_alerts"]
    assert "won" not in trace[2] and "regime" not in trace[2]["outlook"]
    log.reviews[2].receipts.append(late)
    with pytest.raises(ValueError, match="receipt"):
        replay(policy, empty(), log)


def test_future_data_and_changed_origin_rejected(policy: Policy) -> None:
    log = journal()
    log.reviews[0].suspended = True
    assert replay(policy, empty(), log)["trace"][0]["reason"] == "suspended"
    log.reviews[1].receipts[0].received_at += timedelta(seconds=1)
    with pytest.raises(ValueError, match="receipt"):
        replay(policy, empty(), log)
    log.origin_sha256 = "wrong"
    with pytest.raises(ValueError, match="origin"):
        replay(policy, empty(), log)


def test_risk_matched_pairs_and_strict_local_limit() -> None:
    row = {
        "success": 0.8,
        "loss": 0.1,
        "corrected_success": 0.5,
        "corrected_loss": 0.25,
        **outcome(np.array([-120.0, 60.0, 0.0])),
    }
    assert row["won"] and not row["harmed"]
    other = {
        **row,
        "corrected_success": None,
        "corrected_loss": None,
        **outcome(np.array([-120.0, 61.0, 0.0])),
    }
    assert other["harmed"] and not other["won"]
    scores = risk([row, other])
    assert scores["supported"] == 1 and scores["n"] == 2
    assert scores["raw_success_brier"] == pytest.approx(0.04)
    assert scores["corrected_loss_brier"] == 0.0625
    assert risk([other])["raw_success_brier"] is None


def test_incomplete_evaluation_panel_rejected() -> None:
    with pytest.raises(ValueError, match="Incomplete"):
        summary([{"site": SITE, "draw": 0, "regime": REGIMES[0], "end": 8, "policy": "wide"}])
