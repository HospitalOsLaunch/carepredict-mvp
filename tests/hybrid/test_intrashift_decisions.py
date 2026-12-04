"""End-to-end replay, factorial controls and scoring on synthetic observations."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import torch
from pydantic import ValidationError

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import heads
from scripts.evaluate_intrashift import history, receipt, score
from scripts.intrashift_data import DAY, HALF, WARM, observed, origin, probe
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.replay_intrashift import Interval, Observation, point, replay
from scripts.summarize_intrashift import CONTRASTS, detection, first_pair, paired


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(512)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        for n in nets.values():
            torch.nn.init.normal_(n.out.weight, std=0.3)
        return Models(Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC)), "test")


def test_partial_shift_can_change_live_comparison_and_keep_earlier_view(
    tmp_path: Path, models: Models
) -> None:
    site = 12100
    req = origin(site, 0)
    path = observed(site, 0, "always_on")
    query = probe(site, 4, path[:4]).model_copy(update={"samples": 8})
    db = tmp_path / "events.sqlite"
    initial = replay(models, db, query)
    assert initial["cold_start"] and initial["weights"] == point(0)
    # Index 1 is missing until 10:30. Index 4 is also invisible at 10:00.
    rows = []
    for i in (2, 3, 0, 4, 1):
        end = DAY + (i + 1) * HALF
        rows.append(
            Interval(
                index=i,
                released=end,
                recorded=DAY + 5 * HALF if i == 1 else end,
                row=path[i].tolist(),
            )
        )
    obs = Observation(executed="no_op", intervals=rows)
    assert replay(models, db, req, obs)["added"] == 5
    assert replay(models, db, req, obs)["added"] == 0
    early = replay(models, db, query)
    assert early["adaptation"]["received"] == 3
    assert early["adaptation"]["pending"] == 2 and early["adaptation"]["intervals"] == 1
    later = probe(site, 5, path[:5]).model_copy(update={"samples": 8})
    result = replay(models, db, later, horizon="H4")
    assert result["adaptation"]["intervals"] == 5 and not result["cold_start"]
    assert result["weights"] == pytest.approx(result["adaptation"]["posterior"])
    assert (
        result["selected_plan"] == "no_op" and result["recommendation_status"] == "comparison_only"
    )
    assert len(result["mean"][0]) == 8
    assert replay(models, db, query) == early
    assert replay(models, db, later, cadence="shift")["cold_start"]
    single = replay(models, db, later, mix=False)
    assert single["weights"] == point(result["adaptation"]["scale"])


def test_single_factual_input_has_no_future_or_counterfactual_fields() -> None:
    row = {"index": 0, "released": DAY, "recorded": DAY, "row": [[0.0] * 8] * 3}
    for change in (
        {"index": True},
        {"recorded": DAY.replace(tzinfo=None)},
        {"future": 1},
        {"row": [[float("nan")]]},
    ):
        with pytest.raises(ValidationError):
            Interval.model_validate({**row, **change})
    with pytest.raises(ValidationError):
        Observation.model_validate({"executed": "no_op", "intervals": [row], "world": "coupled"})


def test_factorial_holds_likelihoods_fixed_until_release_and_at_completion(models: Models) -> None:
    site = 12100
    immediate = history(site, "off_on", "prompt", models)
    delayed = history(site, "off_on", "delayed", models)
    assert any(r["pending"] for r in delayed)
    for i, (a, b) in enumerate(zip(immediate, delayed, strict=True)):
        assert a["used"] == i
        assert b["used"] <= i
        for r in (a, b):
            assert r["states"]["interval"]["intervals"] == 16 * WARM + r["used"]
            if r["used"] in (0, 16):
                for mode in ("point", "mix"):
                    assert r["weights"]["batch_" + mode] == r["weights"]["interval_" + mode]
            else:
                assert r["states"]["shift"]["shifts"] == WARM
            assert (
                r["weights"]["frozen"]
                == a["weights"]["frozen"]
                == immediate[0]["weights"]["frozen"]
            )
        if b["used"] == i:
            assert a["weights"] == b["weights"]
    assert receipt(DAY, site, 3, "prompt") == (DAY + 4 * HALF, DAY + 4 * HALF)


def test_detection_needs_two_adjacent_ticks_and_preserves_censored_denominator() -> None:
    def row(t: int, on: bool) -> dict[str, Any]:
        return {
            "tick": t,
            "post_change_used": max(0, t - 7),
            "states": {"interval": {"scale": float(on)}},
        }

    assert first_pair([row(5, True), row(7, True)], "interval", True) is None
    assert first_pair([row(5, True), row(6, True)], "interval", True) == 6
    sites = {
        i: {"off_on": {"streams": {"prompt": [row(t, i == 1 and t >= 5) for t in range(17)]}}}
        for i in (1, 2)
    }
    d = detection(sites, "prompt", "interval", "off_on")
    assert d["sites"] == 2 and d["within_four_hours"] == 1 and d["before_feedback"] == 1
    assert d["within_four_from_first"] == 1 and d["median_minutes_confirmed_only"] == 60
    assert paired([0.0, 0.0])["site_bootstrap95"] == [0.0, 0.0]
    assert all(sum(v.values()) == 0 for v in CONTRASTS.values())


def test_probabilistic_metrics_are_scored_against_draws_not_just_means() -> None:
    from scripts.latent_resource_training_data import plans

    req = origin(12100, 0)
    names = [p.name for p in plans(req)]
    n = len(names)
    truth = np.full((2, n, 3), 10.0)
    truth[0, 1:] = 9
    truth[1, 1:] = 11
    forecast = {
        "plans": names,
        "unit_ids": ["U0", "U1", "U2"],
        "predicted_by_unit": truth.mean(0),
        "flagged": [False] * n,
        "choice": "no_op",
        "restricted_choice": "no_op",
        "probability_worse": [[0.5] * 3] * n,
        "total_p10": [30.0] * n,
        "total_p90": [30.0] * n,
    }
    m = score(req, forecast, truth)
    assert m["regret"] == 0 and m["brier_worse"] == 0.25
    assert m["coverage80"] == pytest.approx(1 / n)
    assert m["interval_score80"] == pytest.approx(30 * (n - 1) / n)
