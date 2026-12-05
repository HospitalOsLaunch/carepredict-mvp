"""Hand-calculated controls and complete matched panels for the change experiment."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import Array
from scripts.shift14_data import CONDITIONS, TEST, TICKS
from scripts.shift14_scores import evaluate_row, summarize

Row = dict[str, Any]


def case() -> tuple[Row, dict[str, Array]]:
    a = np.array([[100, 100, 100], [180, 0, 100], [100, 100, 100], [140, 0, 100]], dtype=float)
    block = {
        "forecast": {
            "plans": ["no_op", "A", "B", "AB"],
            "predicted_by_unit": a.tolist(),
            "flagged": [False, True, False, True],
            "total_p10": [300] * 4,
            "total_p90": [300] * 4,
        },
        "calibrated": {"p_loss60": [0, 1, 0, 0.20], "p_success": [0, 0, 0, 0.65]},
        "screen": {"single": "no_op", "combined": "AB"},
    }
    row = {
        "site": TEST[0],
        "tick": 4,
        "condition": "stable",
        "selected_plan": "no_op",
        "monitor": {"stale": False, "drift": False, "withhold": False},
        "actions": {"no_op": [], "A": ["A"], "B": ["B"], "AB": ["A", "B"]},
        "horizons": {h: deepcopy(block) for h in ("H4", "H8")},
    }
    return row, {h: np.repeat(a[None], 10, axis=0) for h in ("H4", "H8")}


def test_common_oracle_compensation_and_withholding_are_distinct() -> None:
    row, y = case()
    row["monitor"].update(stale=True, withhold=True)
    scored = evaluate_row(row, y)
    assert "control" not in row["horizons"]["H4"]
    b = scored["horizons"]["H4"]
    m = b["metrics"]
    assert b["control"]["best"] == 3
    assert m["best_single"] == "A"
    assert m["single"]["regret"] == 60 and m["single"]["gain"] == 0
    combo = m["combined"]
    assert combo["compensated"] and combo["flagged"] and combo["combo"]
    assert combo["worst_unit"] == 40 and combo["harm_vs_best_single"] == -40
    assert combo["gain"] == 60 and combo["success"] == 1 and combo["loss60"] == 0
    assert m["combined_guarded"] == m["single"]
    assert b["forecast"]["flagged"][-1] and b["screen"]["combined"] == "AB"


@pytest.mark.parametrize("effect", [[180, 0, 100], [140, 60, 100], [100, 160, 100]])
def test_compensation_needs_both_lower_maximum_local_harm_and_positive_gain(
    effect: list[int],
) -> None:
    row, y = case()
    y["H4"][:, 3] = effect
    combo = evaluate_row(row, y)["horizons"]["H4"]["metrics"]["combined"]
    assert not combo["compensated"]


def test_unreliability_uses_only_baseline_coverage_and_single_risk_error() -> None:
    row, y = case()
    # Six out of ten baseline totals lie on both closed endpoints.
    # Exactly +60 in a unit does not trigger the strictly larger-than-60 event.
    y["H4"][:4, :] += 1
    y["H4"][:3, 1, 0] = y["H4"][:3, 0, 0] + 60
    y["H8"][:5, :] += 1
    x = evaluate_row(row, y)["horizons"]
    a = x["H4"]["metrics"]["reliability"]
    assert a["coverage"] == 0.60 and not a["bad_interval"]
    assert a["wait_mae"] == pytest.approx(1.2)
    assert a["loss_mae"] == pytest.approx(0.15) and a["brier_loss60"] == pytest.approx(0.15)
    assert a["unreliable"] and a["bad_risk"]
    b = x["H8"]["metrics"]["reliability"]
    assert b["bad_interval"] and b["unreliable"] and not b["bad_risk"]
    assert x["H4"]["control"]["p_loss60"][1] == 0.7


def test_rejects_invalid_shapes_ineligible_proposals_or_overridden_decisions() -> None:
    row, y = case()
    y["H8"][0, 0, 0] = np.nan
    with pytest.raises(ValueError):
        evaluate_row(row, y)
    row, y = case()
    with pytest.raises(ValueError):
        evaluate_row(row, {**y, "H4": y["H4"][:, :, :2]})
    with pytest.raises(ValueError):
        evaluate_row({**row, "selected_plan": "A"}, y)
    with pytest.raises(ValueError):
        evaluate_row({**row, "monitor": {**row["monitor"], "drift": True}}, y)
    row["horizons"]["H8"]["screen"]["single"] = "AB"
    with pytest.raises(ValueError):
        evaluate_row(row, y)
    row["horizons"]["H8"]["screen"]["single"] = "no_op"
    row["horizons"]["H4"]["calibrated"]["p_loss60"][-1] = 0.21
    with pytest.raises(ValueError):
        evaluate_row(row, y)


def panel(*, rare: bool = False) -> list[Row]:
    result = []
    for s in TEST:
        for c in CONDITIONS:
            for t in TICKS:
                row, y = case()
                drift = c in ("shift", "both") and t == 9
                stale = c in ("delay", "both") and t == 9
                row.update(
                    site=s,
                    tick=t,
                    condition=c,
                    monitor={
                        "drift": drift,
                        "stale": stale,
                        "withhold": drift or stale,
                    },
                )
                if c in ("shift", "both") and t != 4:
                    y["H4"] += 1
                if rare:
                    for h in row["horizons"]:
                        if s != TEST[0] or h == "H8":
                            row["horizons"][h]["screen"]["combined"] = "no_op"
                            row["horizons"][h]["calibrated"]["p_success"][-1] = 0.64
                result.append(evaluate_row(row, y))
    return result


def test_complete_paired_panel_distinguishes_conditions_targets_and_null_metrics() -> None:
    rows = panel()
    with pytest.raises(ValueError):
        summarize(rows[:-1] + [rows[0]])
    report = summarize(rows)
    json.dumps(report, allow_nan=False)
    assert report["detection"]["shift"]["drift_by_15"] == 1
    assert report["detection"]["shift"]["median_minutes_if_detected"] == 150
    assert report["detection"]["stable"]["median_minutes_if_detected"] is None
    assert report["detection"]["delay"]["stale_at_9"] == 1
    pooled = report["reliability"]["pooled"]
    monitor = pooled["H4"]["withhold"]
    assert monitor["n"] == 96 and monitor["tp"] == 24 and monitor["fn"] == 24
    assert monitor["sensitivity"] == 0.5 and monitor["specificity"] == 1
    assert monitor["withheld"]["unreliable_rate"] == 1
    assert pooled["H4"]["stale"]["withheld"]["coverage"] is None
    assert pooled["H8"]["withhold"]["sensitivity"] is None
    assert not report["checks"]["H8"]["sensitivity"]
    assert all(report["checks"]["H4"].values())
    plans = report["plans"]["shift"]["H4"]
    assert plans["single"]["loss60"] is None
    assert plans["combined"]["compensated"] == 72
    assert plans["combined_guarded"]["kept"] == 48
    assert plans["combined_guarded"]["success"] == 1
    assert plans["combined_guarded"]["unconditional_success"] == pytest.approx(2 / 3)
    assert plans["contrasts"]["guard_combined"]["gain"]["site_bootstrap95"] == [-20, -20]


def test_rare_reviews_resample_whole_sites_and_keep_undefined_ratios_explicit() -> None:
    report = summarize(panel(rare=True))
    delta = report["plans"]["stable"]["H4"]["contrasts"]["before"]["gain"]
    assert delta["difference"] == pytest.approx(60 / 24)
    assert delta["higher_sites"] == 1 and delta["tied_sites"] == 23
    assert delta["site_bootstrap95"][0] == 0
    assert not report["checks"]["H4"]["gain_improvement"]
    assert not report["checks"]["H8"]["loss60"]
    ci = report["primary_intervals"]
    assert 0 < ci["H4"]["success"]["valid"] < 10000
    assert ci["H4"]["success"]["site_bootstrap95"] == [1, 1]
    assert ci["H8"]["success"] == {"valid": 0, "site_bootstrap95": None}


def test_ties_prefer_single_and_archived_review_cannot_override_monitor_or_hide_flags() -> None:
    row, y = case()
    b = row["horizons"]["H4"]
    b["forecast"]["predicted_by_unit"][1] = b["forecast"]["predicted_by_unit"][3]
    b["calibrated"]["p_loss60"][1] = 0.1
    b["calibrated"]["p_success"][1] = 0.8
    b["screen"]["single"] = "A"
    with pytest.raises(ValueError, match="criteria"):
        evaluate_row(row, y)
    b["screen"]["combined"] = "A"
    assert evaluate_row(row, y)["horizons"]["H4"]["metrics"]["combined"]["flagged"]
    b["review"] = "A"
    row["monitor"].update(stale=True, withhold=True)
    with pytest.raises(ValueError, match="monitor"):
        evaluate_row(row, y)
    b["review"] = "no_op"
    b["forecast"]["flagged_by_unit"] = [[False] * 3] * 4
    with pytest.raises(ValueError, match="alerts"):
        evaluate_row(row, y)
