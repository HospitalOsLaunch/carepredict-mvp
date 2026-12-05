"""The exploratory sign monitor cannot see future rows or relax the frozen policy."""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from scripts.intrashift_stream import STEP, Stream
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.shift14_data import CAL, TEST
from scripts.shift14_direction import NEW, amplitude, directional_score, factual, privileged_score
from scripts.shift14_watch import guard, prefix


def test_extra_alarm_only_adds_holds_and_strict_threshold_preserves_control() -> None:
    row: dict[str, Any] = {
        "monitor": {"withhold": False, "reasons": []},
        "horizons": {"H4": {"review": "A"}},
    }
    held = guard(row, 2.0, 1.0, 3)
    assert held["monitor"]["withhold"] and held["horizons"]["H4"]["review"] == "no_op"
    assert not row["monitor"]["withhold"] and row["horizons"]["H4"]["review"] == "A"
    assert not guard(row, 1.0, 1.0, 3)["monitor"]["directional"]["alarm"]
    held["monitor"]["reasons"] = ["stale_evidence"]
    assert guard(held, 0.1, 1.0, 3)["monitor"]["reasons"] == ["stale_evidence"]
    with pytest.raises(ValueError):
        guard(row, float("nan"), 1.0, 3)
    with pytest.raises(ValueError):
        guard(row, 0.0, 1.0, 0)


def test_new_sites_are_disjoint_prechange_equal_and_privileged_score_requires_postchange_data() -> (
    None
):
    assert not set(NEW) & (set(CAL) | set(TEST))
    req, a = factual(NEW[0], 0, "stable")
    _, b = factual(NEW[0], 0, "shift")
    np.testing.assert_array_equal(a[:4], b[:4])
    assert privileged_score(req, a[:4], amplitude(NEW[0])) == 0
    assert privileged_score(req, b, 0.0) == 0


def test_received_prefix_tracks_late_gaps_and_binds_factual_origin() -> None:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(144)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        models = Models(
            Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC)), "fixture"
        )
    req, x = factual(NEW[0], 0, "shift")
    t = req.origin.at
    with closing(Stream(":memory:", models)) as stream:
        assert not len(prefix(stream, req, t))
        stream.append_many(
            req,
            "no_op",
            [(i, x[i], t + (i + 1) * STEP, t + (8 if i == 1 else i + 1) * STEP) for i in range(5)],
        )
        early = prefix(stream, req, t + 7 * STEP)
        np.testing.assert_array_equal(early, x[:1])
        np.testing.assert_array_equal(prefix(stream, req, t + 8 * STEP), x[:5])
        assert directional_score(models, req, early) == directional_score(models, req, x[:1])
        with pytest.raises(ValueError):
            prefix(stream, req.model_copy(update={"seed": req.seed + 1}), t + 8 * STEP)
        with pytest.raises(ValueError):
            prefix(stream, req, t - STEP)
