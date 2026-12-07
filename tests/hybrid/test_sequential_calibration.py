"""Experimental calibration keeps hidden labels out of application and sites out of fit."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any

import pytest

from scripts.sequential_calibration import (
    MECHANISMS,
    NominationCase,
    apply_calibration,
    crossfit,
    freeze_calibration,
)


def _cases(sites: int = 18, episodes: int = 1) -> tuple[NominationCase, ...]:
    return tuple(
        NominationCase(
            site=site,
            parent_id=f"site-{site}-parent-{episode}",
            tick=tick,
            prior_actions=tick,
            mechanism=mechanism,
            raw_success=0.2 + 0.02 * (site % 5),
            raw_loss=0.1 + 0.01 * (site % 3),
            won=(mechanism == "standard" and site % 3 != 0)
            or (mechanism == "neutral" and site % 4 == 0),
            harmed=mechanism == "reversed" and site % 3 != 0,
        )
        for site in range(sites)
        for episode in range(episodes)
        for tick in (0, 1)
        for mechanism in MECHANISMS
    )


@pytest.fixture(scope="module")
def fitted() -> dict[str, Any]:
    return freeze_calibration(_cases())


def test_plain_json_model_has_no_outcomes_or_current_hidden_mechanism(
    fitted: dict[str, Any],
) -> None:
    restored = json.loads(json.dumps(fitted, allow_nan=False))
    assert restored == fitted
    prediction = apply_calibration(restored, 0.25, 0.11, tick=1, prior_actions=1)
    assert prediction["ready"] is True
    assert set(prediction["support"].values()) == {18}
    assert prediction["qualification"] == "experimental_prediction_diagnostic_only"
    assert "won" not in json.dumps(restored)
    assert "harmed" not in json.dumps(restored)
    assert "mechanism" not in prediction
    assert "outcome" not in prediction
    assert prediction == apply_calibration(restored, 0.25, 0.11, tick=1, prior_actions=1)


def test_predictive_mixture_and_robust_envelope_have_different_semantics(
    fitted: dict[str, Any],
) -> None:
    prediction = apply_calibration(fitted, 0.25, 0.11, tick=0, prior_actions=0)
    p = prediction["p_predictive"]
    robust = prediction["robust_envelope"]
    assert robust["success_lower"] < p["success"]
    assert robust["loss_upper"] > p["loss"]
    assert 0 <= p["success"] + p["loss"] <= 1
    assert 0 <= robust["success_lower"] + robust["loss_upper"] <= 1
    assert prediction["predictive_estimand"] == "equal_mechanism_mixture_at_fixed_raw_scores"
    assert "alpha" not in robust and "confidence" not in robust


def test_extra_branches_do_not_replace_distinct_site_support() -> None:
    many_rows = _cases(sites=5, episodes=25)
    model = freeze_calibration(many_rows)
    prediction = apply_calibration(model, 0.25, 0.11, tick=1, prior_actions=1)
    assert prediction["support"] == dict.fromkeys(MECHANISMS, 5)
    assert prediction["ready"] is False
    assert prediction["reason"] == "insufficient_distinct_sites_per_mechanism"
    assert prediction["p_predictive"] is None and prediction["robust_envelope"] is None
    assert all(not group["maps"] for group in model["strata"].values())
    with pytest.raises(ValueError, match="Duplicate"):
        freeze_calibration((*many_rows, many_rows[0]))


def test_missing_tick_and_after_intervention_stratum_produce_no_probability(
    fitted: dict[str, Any],
) -> None:
    for tick, prior in ((2, 1), (1, 0)):
        result = apply_calibration(fitted, 0.25, 0.11, tick=tick, prior_actions=prior)
        assert result["ready"] is False
        assert result["reason"] == "unseen_decision_stratum"
        assert result["p_predictive"] is None


def test_whole_site_crossfit_excludes_every_parent_and_scores_common_nominations() -> None:
    rows = _cases()
    result = crossfit(rows, folds=3)
    assert result["n_total_nominations"] == len(rows)
    assert result["n_supported_nominations"] == len(rows)
    assert result["support_fraction"] == 1
    by_id = {row.case_hash: row for row in rows}
    audits = {audit["fold"]: audit for audit in result["folds"]}
    for prediction in result["predictions"]:
        row = by_id[prediction["case_hash"]]
        audit = audits[prediction["fold"]]
        assert row.site in audit["heldout_site_ids"]
        assert row.site not in audit["training_site_ids"]
        assert row.parent_hash not in audit["training_parent_hashes"]
        assert row.case_hash not in audit["training_case_hashes"]
        assert not set(audit["training_site_ids"]) & set(audit["heldout_site_ids"])
        assert not set(audit["training_parent_hashes"]) & set(audit["heldout_parent_hashes"])
    brier = result["brier_common_support"]
    assert brier["n_common_nominations"] == len(rows)
    # Equal-sized sites make the declared equal-site score equal this simple mean.
    expected_raw = sum((row.raw_success - row.won) ** 2 for row in rows) / len(rows)
    expected_predictive = sum(
        (prediction["p_predictive"]["success"] - by_id[prediction["case_hash"]].won) ** 2
        for prediction in result["predictions"]
    ) / len(rows)
    assert brier["raw"]["success"] == pytest.approx(expected_raw)
    assert brier["p_predictive"]["success"] == pytest.approx(expected_predictive)
    assert "robust_envelope" not in brier
    json.dumps(result, allow_nan=False)


def test_crossfit_reports_unsupported_sites_without_fabricating_scores() -> None:
    result = crossfit(_cases(sites=6), folds=3)
    assert result["n_supported_nominations"] == 0
    assert result["support_fraction"] == 0
    assert result["brier_common_support"] is None
    assert all(prediction["p_predictive"] is None for prediction in result["predictions"])


def test_raw_and_calibrated_brier_use_the_same_partially_supported_cohort() -> None:
    rows = tuple(row for row in _cases() if row.tick == 0 or row.site < 6)
    result = crossfit(rows, folds=3)
    supported = tuple(row for row in rows if row.tick == 0)
    assert 0 < result["n_supported_nominations"] < len(rows)
    assert result["n_supported_nominations"] == len(supported)
    expected = sum((row.raw_success - row.won) ** 2 for row in supported) / len(supported)
    assert result["brier_common_support"]["raw"]["success"] == pytest.approx(expected)
    assert all(
        prediction["ready"] is (prediction["tick"] == 0) for prediction in result["predictions"]
    )


def test_parent_cannot_cross_sites_or_use_outcome_adaptive_collection() -> None:
    rows = _cases()
    with pytest.raises(ValueError, match="multiple sites"):
        freeze_calibration((*rows, replace(rows[0], site=99)))
    with pytest.raises(ValueError, match="collection"):
        replace(rows[0], collection_policy="fitted_on_own_outcomes")


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), -0.1, 1.1])
def test_invalid_probabilities_are_rejected(bad: Any, fitted: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replace(_cases(sites=1)[0], raw_success=bad)
    with pytest.raises(ValueError):
        apply_calibration(fitted, bad, 0.1, tick=0, prior_actions=0)


def test_clock_targets_empty_input_and_invalid_folds_fail() -> None:
    row = _cases(sites=1)[0]
    for change in (
        {"site": True},
        {"tick": True},
        {"tick": 16},
        {"prior_actions": 1},
        {"won": 1},
        {"won": True, "harmed": True},
    ):
        with pytest.raises(ValueError):
            replace(row, **change)
    with pytest.raises(ValueError, match="nonempty"):
        freeze_calibration(())
    with pytest.raises(ValueError):
        freeze_calibration(_cases(sites=1), min_sites=1)
    for folds in (True, 1, 19):
        with pytest.raises(ValueError):
            crossfit(_cases(), folds=folds)


def test_modified_maps_are_rejected_before_application(fitted: dict[str, Any]) -> None:
    changed = copy.deepcopy(fitted)
    changed["strata"]["first:0"]["maps"]["standard"][0][1] += 1
    with pytest.raises(ValueError, match="content hash"):
        apply_calibration(changed, 0.25, 0.11, tick=0, prior_actions=0)
