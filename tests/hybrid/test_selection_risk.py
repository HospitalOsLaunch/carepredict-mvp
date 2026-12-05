"""Disjoint-site risk calibration, probability coherence and abstention checks."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import numpy as np
import pytest

from scripts.selection_risk import (
    DRAWS,
    RISKS,
    TICKS,
    Array,
    _cohere,
    _logistic,
    _rank,
    _transform,
    anchor,
    apply,
    fit,
)

Row = dict[str, Any]
Record = tuple[int, int, Row, Array]


def forecast() -> Row:
    return {
        "plans": ["no_op", "early"],
        "unit_ids": ["A", "B", "C"],
        "choice": "early",
        "flagged": [False, True],
        "predicted_by_unit": [[100] * 3, [85, 85, 100]],
        "total_p10": [290, 260],
        "total_p90": [310, 280],
        "gain_p10": [0, 20],
        "gain_p90": [0, 40],
        "p_worse": [[0] * 3, [0.2] * 3],
        "p_gain": [0, 0.8],
        "p_loss60": [0, 0.1],
        "p_success": [0, 0.75],
    }


def records() -> list[Record]:
    rows = []
    for site in range(24):
        for tick in TICKS:
            distance = site + (0 if tick == anchor(site) else 30)
            y = np.full((DRAWS, 2, 3), 100.0)
            y[:, 1, 0] = 80
            y[0, 1, 0] += 20 * distance
            rows.append((site, tick, forecast(), y))
    return rows


def identity() -> Row:
    cal = fit(records())
    cal["maps"] = {k: [1.0, 0.0] for k in RISKS}
    return cal


def test_rank_uses_one_site_once_and_joint_takes_max_across_ticks() -> None:
    rows = records()
    cal = fit(rows)
    assert json.loads(json.dumps(cal, allow_nan=False)) == cal == fit(rows[::-1])
    assert cal["rank"] == 20 and _rank(4) == 4
    with pytest.raises(ValueError):
        _rank(3)
    assert set(cal["anchors"].values()) == set(TICKS)
    assert cal["expansion"] == {"total": 19, "gain": 19, "joint_total": 49, "joint_gain": 49}
    r = apply(cal, forecast())
    assert r["total_interval"] == [0, 660]
    assert r["gain_interval"] == [-360, 420]
    assert r["joint_total_interval"] == [0, 1260]
    assert r["joint_gain_interval"] == [-960, 1020]
    for _, _, _, y in rows:
        y[1:, 1] = 1000
    changed = fit(rows)
    assert cal["expansion"] == changed["expansion"]
    assert cal["maps"] != changed["maps"]


def test_nonmaintenance_duplication_does_not_upweight_a_large_menu() -> None:
    rows = records()
    before = fit(rows)
    for i, (s, t, f, y) in enumerate(rows):
        if s < 18:
            continue
        for k in (
            "flagged",
            "predicted_by_unit",
            "total_p10",
            "total_p90",
            "gain_p10",
            "gain_p90",
            *RISKS,
        ):
            f[k].extend([f[k][-1]] * 4)
        f["plans"].extend(list("wxyz"))
        rows[i] = (s, t, f, np.concatenate([y, np.repeat(y[:, 1:], 4, axis=1)], axis=1))
    after = fit(rows)
    for k in RISKS:
        np.testing.assert_allclose(before["maps"][k], after["maps"][k], rtol=0, atol=1e-7)
    assert before["expansion"] == after["expansion"]


def test_single_map_is_monotone_and_can_sharpen_or_flatten() -> None:
    x = np.array([0.1, 0.3, 0.7, 0.9])
    sharp = _logistic([(x, np.array([0.0, 0.0, 1.0, 1.0]))])
    flat = _logistic([(x, 1 - x)])
    assert sharp[0] > 1 and 0 <= flat[0] < 1
    grid = np.linspace(0, 1, 101)
    for ab in (sharp, flat):
        calibrated = _transform(grid, ab)
        assert calibrated[0] == 0 and np.all(np.diff(calibrated) >= 0)
        assert np.isfinite(calibrated).all()


def test_coherence_respects_local_marginals_and_joint_event_bounds() -> None:
    rng = np.random.default_rng(513)
    p = {k: rng.uniform(size=(500, 3) if k == "p_worse" else 500) for k in RISKS}
    p["p_worse"][:2] = [[0, 0, 0], [1, 1, 1]]
    before = p["p_worse"].copy()
    _cohere(p)
    np.testing.assert_array_equal(p["p_worse"], before)
    g, loss, s = (p[k] for k in ("p_gain", "p_loss60", "p_success"))
    assert loss[0] == 0 and g[1] == s[1] == 0
    assert np.all(loss <= before.sum(1))
    assert np.all(g <= 1 - np.maximum(0, before.sum(1) - 2))
    assert np.all(s >= np.maximum(0, g - loss) - 1e-15)
    assert np.all(s <= np.minimum(g, 1 - loss) + 1e-15)


def test_screen_never_executes_or_clears_alerts_and_no_op_gain_is_exact() -> None:
    cal = identity()
    f = forecast()
    before = deepcopy(f)
    r = apply(cal, f)
    assert f == before
    assert not r["abstain"] and r["screen_choice"] == "early"
    assert r["selected_plan"] == "no_op" and r["requires_review"] and r["flagged"] == [False, True]
    f["p_loss60"][1] = 0.32
    f["p_success"][1] = 0.51
    r = apply(cal, f)
    assert r["abstain"] and r["screen_choice"] == r["selected_plan"] == "no_op"
    assert set(r["reasons"]) == {"insufficient_success", "excess_local_risk"}
    f.update(choice="no_op", predicted_by_unit=[[100] * 3, [110] * 3])
    r = apply(cal, f)
    assert r["abstain"] and r["reasons"] == ["maintenance_first"]
    assert r["gain_interval"] == r["joint_gain_interval"] == [0, 0]
    for k in RISKS:
        assert not np.any(r[k][0])


def test_bad_panels_probabilities_and_changed_top_are_rejected() -> None:
    rows = records()
    with pytest.raises(ValueError, match="24"):
        fit(rows[:-1])
    with pytest.raises(ValueError, match="Duplicate"):
        fit([*rows, rows[0]])
    s, t, f, y = rows[0]
    for bad in (y[:1], y - 1000, y * np.nan):
        with pytest.raises(ValueError):
            fit([(s, t, f, bad), *rows[1:]])
    cal = identity()
    for change in (
        {"choice": "no_op"},
        {"p_gain": [0, 1.01]},
        {"flagged": [0, 1]},
        {"plans": ["early", "no_op"]},
        {"gain_p90": [1, 50]},
        {"total_p90": [10, 20]},
    ):
        with pytest.raises(ValueError):
            apply(cal, {**f, **change})
    cal["maps"]["p_worse"] = [-1, 0]
    with pytest.raises(ValueError, match="slope"):
        apply(cal, f)
    cal = identity()
    cal["expansion"]["joint_total"] = 0
    with pytest.raises(ValueError, match="nested"):
        apply(cal, f)
