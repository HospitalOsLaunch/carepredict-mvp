"""Causal replay, persistence and recovery tests for the development adapter."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.regime import SCALES, Evidence, Ledger, estimate, rolling
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import heads
from scripts.evaluate_latent_regime import receipt, world
from scripts.latent_regime import Models
from scripts.latent_regime_data import draw, request
from scripts.latent_residual_fit import Bundle, batch
from scripts.replay_site_adaptation import run
from scripts.summarize_regime import confirmation, detection, transitions

AT = datetime(2026, 11, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def event(day: int, win: int) -> Evidence:
    start = AT + day * DAY
    end = start + timedelta(hours=8)
    scores = tuple(float(80 * ((k == win) - (win == 0))) for k in range(len(SCALES)))
    return Evidence("s", "weights", start, end, end, end, str(day), 42, scores, scores)


def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(511)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        for net in nets.values():
            torch.nn.init.normal_(net.out.weight, std=0.2)
        return Models(
            Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC)), "bundle"
        )


def test_detect_fallback_relearn_and_forget_without_new_data() -> None:
    rows = [event(0, 4)]
    assert estimate([], "graph", AT).scale == 0
    assert estimate(rows, "graph", AT + DAY).scale == 2
    stale = estimate(rows, "graph", AT + 7 * DAY)
    assert stale.scale == 0 and stale.reason == "stale"
    rows.append(event(1, 0))
    assert estimate(rows, "graph", AT + 2 * DAY).scale == 0
    rows.append(event(2, 2))
    state = estimate(rows, "graph", AT + 3 * DAY)
    assert state.scale == 1 and sum(state.posterior) == pytest.approx(1)
    assert rolling(rows[-1:], "graph") == 1
    zeros = (0.0,) * len(SCALES)
    empty = replace(rows[0], trials=0, graph=zeros, linear=zeros)
    assert estimate([empty], "graph", AT + DAY).reason == "no_evidence"
    assert estimate([replace(rows[0], linear=zeros)], "linear", AT + DAY).scale == 0
    with pytest.raises(ValueError):
        replace(empty, graph=rows[0].graph)
    with pytest.raises(ValueError):
        replace(rows[0], recorded=AT)
    with pytest.raises(ValueError):
        replace(rows[0], start=AT.replace(tzinfo=None))
    with pytest.raises(ValueError):
        estimate(rows[::-1], "graph", AT + 3 * DAY)


def test_persistence_out_of_order_arrivals_exact_boundary_and_redelivery(tmp_path: Path) -> None:
    file = tmp_path / "events.sqlite"
    late = replace(event(0, 0), recorded=AT + 3 * DAY)
    recent = event(1, 4)
    with closing(Ledger(file)) as db:
        assert db.append(recent)
        assert db.append(late)
        assert not db.append(replace(late, recorded=AT + 4 * DAY))
        assert db.append(replace(late, site="other"))
        assert db.append(replace(late, bundle="other"))
        with pytest.raises(ValueError, match="Conflicting"):
            db.append(replace(late, source="modified"))
        with pytest.raises(ValueError, match="Conflicting"):
            db.append(replace(late, start=late.start + timedelta(minutes=30)))
    with closing(Ledger(file)) as db:
        assert db.as_of("s", "weights", AT + 3 * DAY - timedelta(microseconds=1)) == [recent]
        assert db.as_of("s", "weights", AT + 3 * DAY) == [late, recent]
        assert not db.as_of("unknown", "weights", AT + 6 * DAY)
        assert estimate(db.as_of("s", "weights", AT + 3 * DAY), "graph", AT + 3 * DAY).scale == 2


def test_factual_input_and_snapshot_cannot_cross_time_site_or_model(tmp_path: Path) -> None:
    m = models()
    old = request(11100, 0)
    current = request(11100, 1).model_copy(update={"samples": 8})
    y = draw(old, 11100, 0, 0)[0, 0]
    obs = {
        "executed": "no_op",
        "path": y.tolist(),
        "released": (old.origin.at + timedelta(hours=8)).isoformat(),
        "recorded": current.origin.at.isoformat(),
    }
    with closing(Ledger(tmp_path / "site.db")) as ledger:
        before = m.decide(ledger, current)
        assert run(m, ledger, old, obs)["added"]
        assert not run(m, ledger, old, obs)["added"]
        after = m.decide(ledger, current)
        assert before.estimate.observations == 0 and after.estimate.observations == 1
        assert m.decide(ledger, old).estimate.observations == 0
        assert m.decide(ledger, request(11101, 1)).estimate.observations == 0
        assert replace(m, key="unknown").decide(ledger, current).estimate.observations == 0
        result = run(m, ledger, current, None)
        assert result["site_adaptation"]["observations"] == 1
        assert result["unit_tradeoffs"]["pareto"]
        assert (
            result["selected_plan"] == "no_op"
            and result["recommendation_status"] == "comparison_only"
        )
        assert before.replay(current)["plans"] == m.physical().replay(current)["plans"]
        with pytest.raises(ValueError):
            after.policy.replay(request(11100, 2))
        with pytest.raises(ValueError):
            run(m, ledger, old, {**obs, "recorded": old.origin.at.isoformat()})
        with pytest.raises(ValueError):
            run(m, ledger, old, {**obs, "path": [y.tolist(), y.tolist()]})
        with pytest.raises(ValueError):
            run(m, ledger, old, {**obs, "executed": "unknown"})


def test_dated_staffing_is_aligned_and_expired_proposals_are_refused() -> None:
    req = request(11100, 1)
    m = models()
    index = next(i for i, p in enumerate(req.plans) if p.id == "nurse")
    path = draw(req, 11100, 1, 0)[0, 0][None, None]
    raw = req.model_dump()
    candidate = raw["plans"][index]
    candidate["reference_at"] = req.origin.at - timedelta(minutes=15)
    expired = ScenarioRequest.model_validate(raw)
    with pytest.raises(ValueError, match="Expired"):
        batch(expired, path, m.bundle.base, m.bundle.weights, factual_plan="nurse")
    for move in candidate["moves"]:
        move["start_min"] += 15
        move["end_min"] += 15
    aligned = ScenarioRequest.model_validate(raw)
    a, b = [
        batch(r, path, m.bundle.base, m.bundle.weights, factual_plan="nurse")
        for r in (req, aligned)
    ]
    torch.testing.assert_close(a, b)


def test_detection_requires_confirmation_and_counts_censoring() -> None:
    assert confirmation([True, False, True, True], True) == 4
    assert confirmation([True, False, True], True) is None
    days = []
    for i in range(24):
        state = 8 <= i < 16
        decision = {"arms": {"adaptive": {"scale": float(state)}}, "received_days": [i - 3]}
        days.append({"day": i, "decisions": {"delayed": {"off_on_off": decision}}})
    rows = transitions(days, "delayed", "off_on_off", "adaptive")
    assert detection(rows)["before_first_feedback"] == 2
    assert detection(rows)["within_four_from_feedback"] == 2
    assert world("off_on_off", 8) == "coupled" and world("off_on_off", 16) == "control"
    assert receipt(11100, 1, "delayed")[1] >= receipt(11100, 1, "prompt")[1]


def test_late_old_observation_rebuilds_history_without_changing_earlier_decisions() -> None:
    # A late report must be processed before the more recent shift. Applying
    # it as fresh evidence on arrival would incorrectly turn the correction off.
    late = replace(event(0, 0), recorded=AT + 2 * DAY)
    recent = event(1, 3)
    cutoff = late.recorded - timedelta(microseconds=1)
    with closing(Ledger(":memory:")) as ledger:
        ledger.append(recent)
        first = estimate(ledger.as_of("s", "weights", cutoff), "graph", cutoff)
        ledger.append(late)
        assert estimate(ledger.as_of("s", "weights", cutoff), "graph", cutoff) == first
        state = estimate(ledger.as_of("s", "weights", late.recorded), "graph", late.recorded)
        assert state.scale == 1.5 and state.observations == 2
        with pytest.raises(ValueError, match="Conflicting"):
            ledger.append(replace(late, recorded=cutoff))


def test_feedback_clock_counts_unsupported_early_matches_separately() -> None:
    days = []
    for i in range(24):
        state = i >= 8
        d = {"arms": {"adaptive": {"scale": int(state)}}, "received_days": []}
        days.append({"day": i, "decisions": {"delayed": {"off_on_off": d}}})
    result = detection(transitions(days, "delayed", "off_on_off", "adaptive"))
    assert result["within_four"] == result["before_first_feedback"] == 1
    assert result["confirmed_from_feedback"] == result["feedback_by_four"] == 0
    assert result["median_from_feedback_confirmed_only"] is None
    assert result["wrong_at_end"] == 1
