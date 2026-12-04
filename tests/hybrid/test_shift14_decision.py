"""End-to-end invariants for the joint menu and reliability display."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest

from scripts import selection_risk as risk
from scripts import shift14_data as data
from scripts.latent_regime import Models
from scripts.shift14_cache import get, put, request
from scripts.shift14_decision import (
    VERSION,
    align_aliases,
    calibrate,
    code,
    compensation,
    forecast,
    labels,
    present,
    screen,
    subset,
    tradeoff,
    validate,
    weights,
)
from scripts.shift14_experiment import design, diagnostic
from scripts.shift14_plans import actions

Row = dict[str, Any]


def case() -> tuple[Row, Row, dict[str, list[str]]]:
    parts = {
        "no_op": [],
        "A": ["A"],
        "B": ["B"],
        "C": ["C"],
        "AB": ["A", "B"],
        "AC": ["A", "C"],
        "BC": ["B", "C"],
    }
    f = {
        "plans": list(parts),
        "unit_ids": ["U0", "U1", "U2"],
        "predicted_by_unit": [
            [200, 100, 100],
            [20, 180, 100],
            [180, 110, 100],
            [220, 100, 100],
            [55, 130, 100],
            [100, 105, 100],
            [130, 105, 100],
        ],
        "flagged": [False] + [True] * 6,
        "flagged_by_unit": [[False] * 3] + [[False, True, False]] * 6,
    }
    c = {
        "p_success": [0.0, 0.5, 0.65, 0.9, 0.7, 0.8, 0.9],
        "p_loss60": [0.0, 0.4, 0.20, 0.05, 0.15, 0.1, 0.05],
    }
    return f, c, parts


def test_compensation_is_separate_from_highest_gain_and_respects_risk_and_alerts() -> None:
    f, c, parts = case()
    assert screen(f, c, parts) == {"single": "B", "combined": "AB"}
    q = compensation(f, c, parts, {})
    assert q == {
        "reference": "A",
        "candidates": ["AC", "BC", "AB"],
        "eligible": ["AC", "BC", "AB"],
        "alternative": "AC",
    }
    effect = tradeoff(f, parts, "AC", "A")
    assert effect and effect["alerts"] == [False, True, False]
    assert effect["change_vs_reference"] == [80, -75, 0]
    assert effect["joint_minus_sum_of_individual_changes"] == [60, -75, 0]
    c["p_loss60"][5:] = [0.201, 0.5]
    assert compensation(f, c, parts, {})["alternative"] == "AB"
    c["p_success"][4] = 0.64
    assert compensation(f, c, parts, {})["alternative"] is None
    assert screen(f, c, parts)["combined"] == "B"


def test_exact_alias_cannot_create_eligibility_and_uses_all_active_draws() -> None:
    f, c, parts = case()
    n = len(parts)
    x = np.broadcast_to(np.arange(n)[None, None, :, None], (7, 32, n, 3)).astype(float)
    x[:, :, 4] = x[:, :, 1]
    x[1, -1, 4, -1] += 1
    c.update(p_gain=list(c["p_success"]), p_worse=[[float(i) / 10] * 3 for i in range(n)])
    assert align_aliases(f["plans"], parts, x, np.ones(7) / 7, c) == {}
    aliases = align_aliases(f["plans"], parts, x, np.eye(7)[0], c)
    assert aliases == {"AB": "A"}
    assert all(c[k][4] == c[k][1] for k in risk.RISKS)
    assert "AB" not in compensation(f, c, parts, aliases)["candidates"]
    f["predicted_by_unit"][4] = f["predicted_by_unit"][1]
    c["p_success"][1] = c["p_success"][4] = 0.8
    c["p_loss60"][1] = c["p_loss60"][4] = 0.1
    assert screen(f, c, parts)["combined"] == "A"


def test_held_replay_suppresses_risks_and_alternatives_preserving_all_alerts() -> None:
    f, c, parts = case()
    b = {
        "forecast": f,
        "weights": np.eye(7)[0].tolist(),
        "calibrated": c,
        "review": "AB",
        "aliases": {},
        "compensation": compensation(f, c, parts, {}),
    }
    row: Row = {
        "actions": parts,
        "labels": {},
        "selected_plan": "no_op",
        "monitor": {"withhold": False},
        "horizons": {"H4": b},
    }
    arrays = {"means": np.zeros((7, len(parts), 16, 3, 8))}
    shown = present(row, arrays)["horizons"]["H4"]
    assert shown["review"] == "AB" and shown["compensation_for_review"] == "AC"
    assert shown["compensation_effects"]["alerts"] == [False, True, False]
    assert shown["probabilities"] == c
    row["monitor"]["withhold"] = True
    with pytest.raises(ValueError):
        present(row, arrays)
    b["review"] = "no_op"
    held = present(row, arrays)["horizons"]["H4"]
    assert (
        held["probabilities"]
        is held["compensation_for_review"]
        is held["compensation_effects"]
        is None
    )
    assert held["flagged_by_unit"] == f["flagged_by_unit"]
    assert not held["requires_human_review"]


def test_forecast_partition_calibrates_only_alternatives_with_same_no_op() -> None:
    req = request(data.CAL[0], 4, "stable")
    parts = actions(req)
    assert set(labels(req)) == {n for n, v in parts.items() if len(v) <= 1}
    x = np.random.default_rng(42).uniform(1, 200, (7, 32, len(parts), 3))
    f = forecast(req, x, np.eye(7)[0])
    a, b = [subset(f, parts, g) for g in ("single", "joint")]
    assert set(a[0]) & set(b[0]) == {0}
    assert sorted(a[0] + b[0][1:]) == list(range(len(parts)))
    maps = {}
    for group, (ids, sub) in zip(("single", "joint"), (a, b), strict=True):
        maps[group] = risk.fit([(s, t, sub, x[0][:, ids]) for s in data.CAL for t in data.TICKS])
    c = calibrate(f, parts, maps)
    assert all(np.all(np.asarray(c[k][0]) == 0) for k in risk.RISKS)
    assert np.all(np.asarray(c["p_success"]) + c["p_loss60"] <= 1 + 1e-12)
    np.testing.assert_allclose(f["predicted_by_unit"], x[0].mean(0))
    with pytest.raises(ValueError):
        forecast(req, x[:, :30], np.eye(7)[0])


def test_chronology_and_model_binding_before_comparison() -> None:
    design()
    req = request(data.TEST[0], 4, "stable")
    models = cast(Models, SimpleNamespace(key="frozen"))
    cal = {
        "version": VERSION,
        "scope": "synthetic_development",
        "bundle": "frozen",
        "sources": code(),
        "monitor": {"bundle": "frozen"},
        "available_at": req.origin.at.isoformat(),
    }
    validate(cal, models, req)
    change: Row
    for change in (
        {"sources": {}},
        {"bundle": "different"},
        {"available_at": (req.origin.at + timedelta(seconds=1)).isoformat()},
    ):
        with pytest.raises(ValueError):
            validate({**cal, **change}, models, req)
    np.testing.assert_equal(weights({"cold_start": True}, "H8"), np.eye(7)[0])


def test_cache_rejects_changes_in_request_and_values(tmp_path: Path) -> None:
    path = tmp_path / "a.npz"
    put(path, {"req": "a"}, {"cost": np.ones(3)})
    assert get(path, {"req": "a"}, {"cost": (3,)})["cost"].sum() == 3
    with pytest.raises(ValueError):
        get(path, {"req": "b"}, {"cost": (3,)})
    with np.load(path) as old:
        checksum = old["checksum"]
    np.savez_compressed(path, checksum=checksum, cost=np.zeros(3))
    with pytest.raises(ValueError):
        get(path, {"req": "a"}, {"cost": (3,)})


def test_diagnostic_counts_only_prospectively_chosen_compensation() -> None:
    f, c, parts = case()
    b = {
        "forecast": f,
        "compensation": compensation(f, c, parts, {}),
        "aliases": {},
        "screen": screen(f, c, parts),
        "common_screen": "B",
        "control": {"by_unit": f["predicted_by_unit"], **c},
    }
    row: Row = {"actions": parts, "horizons": {"H4": b}, "monitor": {"withhold": True}}
    result = diagnostic([row], "H4")
    assert result["confirmed"] == 1 and result["confirmed_after_hold"] == 0
    assert result["common_changed"] == 1 and result["common_gain"] == 10
