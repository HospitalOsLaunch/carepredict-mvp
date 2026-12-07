"""Paired physical outcomes, site uncertainty and distinct local/path loss events."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from scripts.sequential_metrics import summarize


def _row(
    site: int,
    arm: str,
    guard: list[float],
    tail: list[float] | None = None,
    *,
    episode: int = 0,
) -> dict[str, Any]:
    return {
        "site": site,
        "episode": episode,
        "mechanism": "standard",
        "pressure": "saturation",
        "arm": arm,
        "guard_wait_by_unit": guard,
        "tail_wait_by_unit": tail if tail is not None else [20.0, 40.0],
        "interventions": 0 if arm == "maintain" else 2,
        "nominations": 0 if arm == "maintain" else 16,
        "qualified_nominations": 0 if arm == "maintain" else 3,
        "calibration_ready": 0 if arm == "maintain" else 8,
        "later_nominations": 0 if arm == "maintain" else 4,
        "later_calibration_ready": 0 if arm == "maintain" else 2,
        "verification_attempts": 0,
        "verification_passed": 0,
        "local_harm_executed": 0,
        "alpha_spent": 0.0,
        "physics_max_error": 0.0,
    }


def _panel() -> list[dict[str, Any]]:
    return [
        _row(site, arm, guard)
        for site in range(3)
        for arm, guard in (
            ("maintain", [100.0, 200.0]),
            ("B", [95.0, 195.0]),
            ("C", [90.0, 190.0]),
            ("D", [85.0, 185.0]),
        )
    ]


def test_paired_gains_and_cross_arm_differences_are_not_oracle_regret() -> None:
    result = summarize(_panel(), bootstrap_seed=12, bootstrap_replicates=100)
    assert result["n_sites"] == 3 and result["n_paired_guards_per_arm"] == 3
    c = result["arms"]["C"]
    assert c["estimates"]["gain_guard_patient_minutes"] == {"estimate": 20.0, "ci95": [20.0, 20.0]}
    assert result["paired_comparisons"]["C_vs_B"]["gain_guard_patient_minutes"]["estimate"] == 10
    assert result["paired_comparisons"]["D_vs_B"]["gain_guard_patient_minutes"]["estimate"] == 20
    assert result["paired_comparisons"]["D_vs_C"]["gain_guard_patient_minutes"]["estimate"] == 10
    assert "regret" not in json.dumps(result)
    assert result == summarize(_panel(), bootstrap_seed=12, bootstrap_replicates=100)
    json.dumps(result, allow_nan=False)


def test_a_guard_can_improve_globally_and_still_have_a_large_unit_loss() -> None:
    rows = [
        _row(site, arm, guard)
        for site in range(3)
        for arm, guard in (("maintain", [100.0, 200.0]), ("raw", [170.0, 100.0]))
    ]
    result = summarize(rows, bootstrap_replicates=100)["arms"]["raw"]
    assert result["estimates"]["gain_guard_patient_minutes"]["estimate"] == 30
    assert result["estimates"]["whole_guard_loss_fraction"]["estimate"] == 1
    assert result["estimates"]["whole_guard_loss_fraction"]["ci95"] is None
    assert result["worst_observed_unit_delta_guard_patient_minutes"] == 70
    assert result["observed_counts"]["local_harm_executed"] == 0
    assert result["rates"]["local_harm_fraction_of_executed_interventions"]["estimate"] == 0
    assert result["rates"]["local_harm_fraction_of_executed_interventions"]["ci95"] is None


def test_tail_is_counted_separately_and_can_reverse_the_guard_gain() -> None:
    rows = [_row(site, "maintain", [100.0, 200.0], [20.0, 40.0]) for site in range(3)] + [
        _row(site, "raw", [95.0, 195.0], [40.0, 50.0]) for site in range(3)
    ]
    result = summarize(rows, bootstrap_replicates=100)["arms"]["raw"]["estimates"]
    assert result["gain_guard_patient_minutes"]["estimate"] == 10
    assert result["gain_tail_patient_minutes"]["estimate"] == -30
    assert result["gain_total_patient_minutes"]["estimate"] == -20


def test_sites_have_equal_weight_despite_unequal_numbers_of_episodes() -> None:
    rows = []
    for site, episodes, gain in ((0, 10, 100.0), (1, 1, 0.0)):
        for episode in range(episodes):
            rows.extend(
                [
                    _row(site, "maintain", [100.0, 200.0], episode=episode),
                    _row(site, "raw", [100.0 - gain, 200.0], episode=episode),
                ]
            )
    result = summarize(rows, bootstrap_seed=21, bootstrap_replicates=200)
    gain = result["arms"]["raw"]["estimates"]["gain_guard_patient_minutes"]
    assert gain["estimate"] == 50
    assert gain["ci95"] == [0.0, 100.0]
    assert result["uncertainty"]["method"] == "paired_site_cluster_percentile_bootstrap"


def test_support_denominators_include_all_nominations_and_later_nominations() -> None:
    result = summarize(_panel(), bootstrap_replicates=100)
    rates = result["arms"]["C"]["rates"]
    assert rates["calibration_support_all_nominations"]["estimate"] == 0.5
    assert rates["calibration_support_all_nominations"]["ci95"] is None
    assert rates["calibration_support_after_action"]["estimate"] == 0.5
    assert rates["intervention_fraction_of_nominations"]["estimate"] == 0.125
    assert rates["verification_pass_fraction"]["estimate"] is None
    assert (
        result["arms"]["maintain"]["rates"]["calibration_support_all_nominations"]["estimate"]
        is None
    )


def test_zero_observed_losses_do_not_produce_a_zero_upper_risk_limit() -> None:
    result = summarize(_panel(), bootstrap_replicates=100)
    loss = result["arms"]["C"]["estimates"]["whole_guard_loss_fraction"]
    assert loss["estimate"] == 0
    assert loss["ci95"] is None
    assert "cannot_bound_unseen_risk" in loss["interval_reason"]
    baseline_gain = result["arms"]["maintain"]["estimates"]["gain_guard_patient_minutes"]
    assert baseline_gain == {"estimate": 0.0, "ci95": [0.0, 0.0]}


def test_missing_diagnostics_are_unmeasured_and_single_site_has_no_interval() -> None:
    row = _row(0, "maintain", [100.0, 200.0])
    del row["physics_max_error"]
    del row["alpha_spent"]
    del row["later_calibration_ready"]
    result = summarize([row], bootstrap_replicates=100)["arms"]["maintain"]
    assert result["max_measured_physics_error"] is None
    assert result["max_alpha_spent_per_guard"] is None
    assert "later_calibration_ready" in result["defaulted_counter_fields"]
    assert result["estimates"]["gain_guard_patient_minutes"]["ci95"] is None


def test_duplicate_incomplete_or_dimension_mismatched_panels_are_rejected() -> None:
    rows = _panel()
    with pytest.raises(ValueError, match="Duplicate"):
        summarize([*rows, rows[0]])
    with pytest.raises(ValueError, match="complete paired"):
        summarize(rows[:-1])
    with pytest.raises(ValueError, match="maintain"):
        summarize([row for row in rows if row["arm"] != "maintain"])
    changed = copy.deepcopy(rows)
    changed[1]["guard_wait_by_unit"] = [100.0]
    changed[1]["tail_wait_by_unit"] = [10.0]
    with pytest.raises(ValueError, match="unit dimensions"):
        summarize(changed)


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), -1.0])
def test_invalid_physical_measurements_are_rejected(bad: Any) -> None:
    rows = _panel()
    rows[0]["guard_wait_by_unit"][0] = bad
    with pytest.raises(ValueError):
        summarize(rows)


def test_boolean_counts_and_impossible_denominators_are_rejected() -> None:
    rows = _panel()
    rows[1]["interventions"] = True
    with pytest.raises(ValueError):
        summarize(rows)
    rows = _panel()
    rows[1]["calibration_ready"] = 17
    with pytest.raises(ValueError, match="cannot exceed"):
        summarize(rows)
    with pytest.raises(ValueError):
        summarize(_panel(), bootstrap_seed=True)
    with pytest.raises(ValueError):
        summarize(_panel(), bootstrap_replicates=0)


def test_actual_guard_duration_is_reported_without_claiming_eight_hours() -> None:
    unspecified = summarize(_panel(), bootstrap_replicates=100)
    assert unspecified["observation_window"]["guard_minutes"] is None
    assert unspecified["observation_window"]["guard_scope"] == "supplied_guard"
    assert unspecified["whole_guard_loss_definition"]["guard_minutes"] is None
    rows = [dict(row, guard_minutes=60, tail_minutes=240) for row in _panel()]
    result = summarize(rows, bootstrap_replicates=100)
    assert result["observation_window"]["guard_minutes"] == 60
    assert result["observation_window"]["total_minutes"] == 300
    assert result["whole_guard_loss_definition"]["guard_minutes"] == 60
    assert result["whole_guard_loss_definition"]["passive_tail_minutes"] == 240
    assert result["arms"] == unspecified["arms"]


def test_inconsistent_partial_or_boolean_duration_metadata_is_rejected() -> None:
    rows = [dict(row, guard_minutes=480, tail_minutes=240) for row in _panel()]
    rows[-1]["guard_minutes"] = 60
    with pytest.raises(ValueError, match="durations must agree"):
        summarize(rows)
    rows[-1]["guard_minutes"] = 480
    del rows[-1]["tail_minutes"]
    with pytest.raises(ValueError, match="metadata must cover"):
        summarize(rows)
    rows[-1]["tail_minutes"] = True
    with pytest.raises(ValueError, match="integer"):
        summarize(rows)
