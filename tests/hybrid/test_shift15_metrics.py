"""Small exact paired panels for the robust planning experiment."""

from __future__ import annotations

import json
from itertools import product

import pytest

from scripts.shift15_metrics import HORIZONS, POLICIES, REGIMES, Row, summary


def _rows() -> list[Row]:
    return [
        {
            "site": s,
            "draw": d,
            "horizon": h,
            "regime": r,
            "policy": p,
            "initial": 0,
            "final": 0,
            "changed_at": None,
            "delta": [0, 0, 0],
        }
        for s, d, h, r, p in product(range(2), range(4), HORIZONS, REGIMES, POLICIES)
    ]


def test_abstention_and_strict_local_boundary() -> None:
    rows = _rows()
    for row in rows:
        if row["policy"] == "adaptive" and row["draw"] < 3:
            row.update(
                final=1, changed_at=1, delta=[[-90, 60, 0], [-91, 61, 0], [0, 0, 0]][row["draw"]]
            )
    report = summary(rows)
    assert report == summary(rows[::-1])
    json.dumps(report, allow_nan=False)
    h = report["horizons"]["H4"]
    a = h["regimes"]["stable"]["adaptive"]
    assert a == {
        "n": 8,
        "actions": 6,
        "changes": 6,
        "coverage": 0.75,
        "change_rate": 0.75,
        "gain": 15,
        "mean_delta": [-45.25, 30.25, 0],
        "success_given_action": 1 / 3,
        "severe_given_action": 1 / 3,
        "severe": 0.25,
    }
    assert h["regimes"]["stable"]["robust"]["severe_given_action"] is None
    assert not any(h["verdicts"]["robust"].values())
    assert h["verdicts"]["adaptive"] == {
        "gain": True,
        "coverage": True,
        "success": False,
        "severe": False,
        "passed": False,
    }


def test_worst_regime_reselected_per_policy_in_every_site_resample() -> None:
    # Site 0 gains (2,10,10), site 1 gains (10,2,10), nominal (1,1,1).
    # Mean worst gain contrast = 6-1. Resampling both copies of one site gives
    # 2-1. Fixing the worst regime before resampling would incorrectly allow 9.
    rows = _rows()
    for row in rows:
        p, s, r = row["policy"], row["site"], row["regime"]
        gain = 2 if (s, r) in {(0, "stable"), (1, "neutral")} else 10
        if p == "nominal":
            gain = 1
        if p == "adaptive":
            gain += 2
        row.update(initial=1, final=1, delta=[-gain, 0, 0])
    h = summary(rows)["horizons"]["H8"]
    assert h["contrasts"]["robust_vs_nominal"]["worst"] == {"estimate": 5, "low": 1, "high": 5}
    assert h["contrasts"]["robust_vs_nominal"]["stable"] == {"estimate": 5, "low": 1, "high": 9}
    assert h["contrasts"]["adaptive_vs_robust"]["worst"] == {"estimate": 2, "low": 2, "high": 2}
    assert all(v["passed"] for v in h["verdicts"].values())
    # Duplicate every draw under a fresh ID. Site-level uncertainty cannot shrink.
    doubled = rows + [dict(row, draw=row["draw"] + 4) for row in rows]
    assert summary(doubled)["horizons"]["H8"]["contrasts"] == h["contrasts"]


def test_one_bad_regime_blocks_a_positive_gain_verdict() -> None:
    rows = _rows()
    for row in rows:
        if row["policy"] == "robust":
            delta = [-120, 61 if row["regime"] == "reversed" else 0, 0]
            row.update(initial=1, final=1, delta=delta)
    verdict = summary(rows)["horizons"]["H4"]["verdicts"]["robust"]
    assert verdict["gain"] and not verdict["severe"] and not verdict["passed"]


@pytest.mark.parametrize(
    "bad",
    [
        {"delta": [1, 0, 0]},
        {"delta": [0, float("nan"), 0]},
        {"delta": [True, 0, 0]},
        {"delta": [0, 0]},
        {"changed_at": 1},
        {"changed_at": 8, "final": 1},
        {"policy": "unknown"},
        {"draw": True},
        {"site": -1},
    ],
)
def test_reject_invalid_row(bad: Row) -> None:
    rows = _rows()
    rows[0].update(bad)
    with pytest.raises(ValueError):
        summary(rows)


def test_reject_missing_and_duplicate_pairs() -> None:
    rows = _rows()
    with pytest.raises(ValueError):
        summary(rows[1:])
    with pytest.raises(ValueError):
        summary(rows[1:] + [rows[-1]])
