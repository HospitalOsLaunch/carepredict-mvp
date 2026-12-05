"""Fast comparisons must agree with the public scenario engine at both horizons."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual, SiteCorrection, fingerprint
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads, simulate
from scripts.latent_regime_data import draw, request
from scripts.latent_residual_fit import Policy
from scripts.regime_replay import Replay, frontier


def test_frontier_preserves_ties_and_can_exclude_maintenance() -> None:
    names = ["no_op", "even", "tie", "fast", "dominated"]
    costs = np.array([[10, 10, 10], [8, 8, 8], [8, 8, 8], [0, 1, 14], [1, 1, 14]], dtype=float)
    assert frontier(names, costs) == ["even", "tie", "fast"]
    # A larger gain for everyone dominates maintenance even if we retain it
    # separately as a fallback. Potentially harmful fast plans still need review.
    assert frontier(["no_op", "fast"], costs[[0, 3]]) == ["no_op", "fast"]


def test_three_ward_replay_matches_both_full_horizons_and_scores_paired_truth() -> None:
    req = request(11100, 6).model_copy(update={"samples": 11})
    physical = Policy(GraphWorld(), heads())
    net = Residual("graph")
    with torch.no_grad():
        net.out.weight.fill_(0.12)
        net.out.bias.fill_(-0.5)
    c = SiteCorrection(
        physical.base,
        fingerprint(physical.weights),
        req.origin.hospital_id,
        req.origin.at,
        "test",
        net,
        1.5,
    )
    policy = replace(physical, correction=c)
    replay = Replay(req, physical)
    replay.verify(policy)
    forecast = replay.forecast(policy)
    truth = np.stack([draw(req, 11100, 6, i)[1] for i in (1, 2)])
    result = replay.score(forecast, truth)
    for h, row in result.items():
        assert row["fallback"] == "no_op" and row["pareto"] == forecast[h]["pareto"]
        assert row["unit_ids"] == ["U0", "U1", "U2"]
        assert len(row["control_flagged"]) == len(row["plans"])
        assert not row["control_flagged"][0]
        i = row["plans"].index(row["choice"])
        assert row["metrics"]["worst_unit_change"] == pytest.approx(
            row["control_worst_unit_change"][i]
        )
        assert row["metrics"]["regret"] >= 0
    truth[0, 0, 0, 0, 0] += 1
    with pytest.raises(ValueError, match="inconsistent"):
        replay.score(forecast, truth)


def test_cache_checks_even_zero_scale_and_tracks_changed_network() -> None:
    req = request(11100, 6).model_copy(update={"samples": 8})
    base = Policy(GraphWorld(), heads())
    net = Residual("linear")
    c = SiteCorrection(
        base.base,
        fingerprint(base.weights),
        req.origin.hospital_id,
        req.origin.at,
        "test",
        net,
        0,
        decision_at=req.origin.at,
    )
    replay = Replay(req, base)
    baseline = replay.forecast(base)
    with patch("scripts.regime_replay.simulate", wraps=simulate) as run:
        result = replay.forecast(replace(base, correction=c))
        assert result == baseline and not run.called
        result["H4"]["plans"].clear()
        assert replay.forecast(base) == baseline
        for invalid in (
            replace(c, hospital_id="other"),
            replace(c, available_at=req.origin.at + timedelta(minutes=1)),
            replace(c, decision_at=req.origin.at - timedelta(days=1)),
            replace(c, heads_sha256="stale"),
        ):
            with pytest.raises(ValueError, match="paired weights"):
                replay.forecast(replace(base, correction=invalid))
        with pytest.raises(ValueError, match="original physical"):
            replay.forecast(replace(base, weights={**base.weights, "noise": 123}))
        with pytest.raises(ValueError, match="original physical"):
            replay.forecast(replace(base, base=GraphWorld()))
        active = replace(base, correction=replace(c, scale=1.0))
        assert replay.forecast(active) == baseline
        count = run.call_count
        assert count == len(replay.names)
        replay.forecast(replace(base, correction=replace(c, scale=1.0, name="other policy")))
        assert run.call_count == count
        with torch.no_grad():
            net.out.bias.fill_(1.5)
        assert replay.forecast(active) != baseline
        assert run.call_count == 2 * count
