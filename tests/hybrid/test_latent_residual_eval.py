"""Small paired controls for the residual evaluation, independent of trained weights."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from scripts.evaluate_latent_residual import PRIMARY, compare, rank, score
from scripts.latent_resource_training_data import outcomes, plans, request


def test_ranking_preserves_no_op_and_measures_tradeoffs_against_common_comparator() -> None:
    req = request(9100)
    names = ["no_op", "auto-dispatch-0", "clean-U1"]
    predicted = np.array([[100, 100], [20, 120], [90, 90]], dtype=float)
    realized = np.array(
        [
            [[100, 100], [10, 130], [75, 75]],
            [[100, 100], [30, 130], [75, 75]],
        ],
        dtype=float,
    )
    result = rank(req, names, predicted, realized, [True, True, False])
    assert result["choice"] == "auto-dispatch-0"
    assert result["restricted_choice"] == "clean-U1"
    assert result["control_best_by_half"] == ["auto-dispatch-0", "clean-U1"]
    m = result["metrics"]
    assert m["regret"] == m["restricted_regret"] == 0
    # The two plans tie on mean cost. The independently scored half-sample
    # comparator pays 155, so a fixed plan beats it on these outcomes.
    assert m["minus_split_comparator"] == -5
    assert m["wait_change"] == m["restricted_wait_change"] == -50
    assert m["worst_unit_change"] == 30 and m["harmed_units"] == 1
    assert m["restricted_worst_unit_change"] == -25 and m["restricted_harmed_units"] == 0
    assert m["priority_effect_mae"] == 5 and m["effect_mae"] == 10
    veto = rank(req, names, predicted, realized, [True] * 3)
    assert veto["restricted_choice"] == "no_op"
    assert veto["metrics"]["restriction_cost"] == 50
    assert veto["metrics"]["restricted_regret"] == 50
    with pytest.raises(ValueError, match="paired"):
        rank(req, names, predicted, realized[:1], [False] * 3)


def test_bootstrap_keeps_sites_paired_and_counts_actual_local_harm() -> None:
    req = request(9100)
    names = ["no_op", "clean-U1"]
    rows = []
    for saved in (10, 70):
        observed = np.array([[100, 100], [90 - saved, 110]], dtype=float)
        truth = np.stack((observed, observed))
        primary = rank(req, names, observed, truth, [False, True])
        other = rank(req, names, observed + np.array([[0, 0], [2, 2]]), truth, [False, True])
        rows.append({PRIMARY: {**primary, "scale": 1.0}, "physical": {**other, "scale": 0.0}})
    result = compare(rows)
    assert result["means"][PRIMARY]["wait_change"] == -40
    d = result["primary_minus_reference"]["physical"]
    assert d["effect_mae"] == {"difference": -2.0, "site_bootstrap95": [-2.0, -2.0]}
    assert d["wait_change"]["site_bootstrap95"] == [0, 0]
    counts = result["counts_and_extremes"][PRIMARY]
    assert counts["sites_with_harm"] == 2 and counts["restricted_sites_with_harm"] == 0
    assert counts["restriction_changed_choice"] == 2
    assert result["unstable_control_sites"] == 0


def test_replay_checks_individual_forecasts_conservation_and_nonrecommendation() -> None:
    req = request(9100)
    menu = plans(req)
    paths, _ = outcomes(req, 9100, 0, 2, menu)
    rows = [
        {
            "id": p.name,
            "dispatch": {},
            "stay_overrides": [],
            "requires_unit_review": False,
            "mean": paths[:, i].mean(0).tolist(),
            "examples": paths[:, i].tolist(),
        }
        for i, p in enumerate(menu)
    ]
    replay: dict[str, Any] = {
        "selected_plan": "no_op",
        "review_plan_id": None,
        "stays": [],
        "plans": rows[::-1],
    }
    signatures: dict[int, bytes] = {}
    assert score(req, replay, paths, signatures)["metrics"]["effect_mae"] == pytest.approx(0)
    replay["stays"] = [{"id": "changed"}]
    with pytest.raises(ValueError, match="individual"):
        score(req, replay, paths, signatures)
    replay["stays"] = []
    replay["review_plan_id"] = "change"
    with pytest.raises(ValueError, match="recommendation"):
        score(req, replay, paths, signatures)
    replay["review_plan_id"] = None
    replay["plans"][0]["examples"][0][0][0][0] += 1
    with pytest.raises(ValueError, match="inconsistent"):
        score(req, replay, paths, signatures)
