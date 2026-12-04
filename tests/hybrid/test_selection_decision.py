"""Regression tests for the learnable gate, decision provenance and measured abstention."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pytest
from scipy.optimize import check_grad  # type: ignore[import-untyped]

from scripts import selection_gate as gate
from scripts.adaptive_replay import freeze, read, validate_snapshot
from scripts.selection_data import origin
from scripts.selection_pool import FEATURES, View
from scripts.selection_scores import interval_metrics, score
from scripts.summarize_selection import paired, screen


def view(sign: float) -> View:
    effects = np.zeros((3, 2, 3))
    effects[:, 1, 0] = [-90, 90, 0]
    features = np.zeros(len(FEATURES))
    features[0] = float(sign > 0)
    return cast(
        View,
        SimpleNamespace(
            names=["no_op", "clean"], units=["A", "B", "C"], effects=effects, features=features
        ),
    )


def test_analytic_gradient_and_gate_learn_context_without_site_identifiers() -> None:
    rows = []
    cases = []
    for sign in (-1.0, 1.0) * 8:
        v = view(sign)
        y = np.full((4, 2, 3), 100.0)
        y[:, 1, 0] += 90 * sign
        rows.append((v, y))
        cases.append((v.effects, y.mean(0) - y.mean(0)[0]))
    x = np.column_stack((np.ones(len(rows)), np.arange(len(rows), dtype=float) % 2)).astype(
        np.float64
    )
    err = check_grad(
        lambda t: gate.objective(t, x, cases)[0],
        lambda t: gate.objective(t, x, cases)[1],
        np.asarray([0.2, -0.1, 0.3, 0.1]),
    )
    assert err < 1e-6
    gates = {k: gate.fit(rows, adaptive=k == "adaptive") for k in ("adaptive", "fixed")}
    a, b = [gate.policies(gates, view(s), cold=False) for s in (-1.0, 1.0)]
    assert a["fixed"] == b["fixed"]
    assert a["winner"] == [1, 0, 0] and b["winner"] == [0, 1, 0]
    assert gates["adaptive"]["loss"] < gates["fixed"]["loss"]
    for w in a.values():
        assert min(w) >= 0 and sum(w) == pytest.approx(1)
    assert all(w == [1, 0, 0] for w in gate.policies(gates, view(1), cold=True).values())
    with pytest.raises(ValueError):
        gate.fit([], adaptive=True)
    with pytest.raises(ValueError):
        gate.explain(gates["fixed"], view(1).features, adaptive=True)


def test_date_boundary_required_and_frozen_files_reject_drift(tmp_path: Path) -> None:
    req = origin(13300, 0)
    selector = {"available_at": req.origin.at.isoformat()}
    validate_snapshot(req, selector)
    with pytest.raises(ValueError):
        validate_snapshot(
            req, {"available_at": (req.origin.at + timedelta(microseconds=1)).isoformat()}
        )
    with pytest.raises(ValueError):
        validate_snapshot(req.model_copy(update={"samples": 64}), selector)
    path = tmp_path / "record.json"
    freeze(path, selector)
    freeze(path, selector)
    assert read(path) == selector
    with pytest.raises(ValueError):
        freeze(path, {"available_at": "other"})
    path.write_text(path.read_text().replace("2026", "2027"))
    with pytest.raises(ValueError):
        read(path)


def test_abstention_keeps_unrestricted_comparator_and_nullable_conditional_rates() -> None:
    y = np.full((32, 2, 3), 100.0)
    y[:, 1, 0] = 50
    probs = {
        "p_success": [0.0, 0.6],
        "p_gain": [0.0, 0.6],
        "p_loss60": [0.0, 0.1],
        "p_worse": [[0.0] * 3, [0.1] * 3],
    }
    f = {
        **probs,
        "plans": ["no_op", "clean"],
        "predicted_by_unit": y.mean(0).tolist(),
        "flagged": [False, True],
        "choice": "clean",
        "total_p10": [200, 200],
        "total_p90": [400, 400],
        "gain_p10": [0, -100],
        "gain_p90": [0, 100],
    }
    c = {
        **probs,
        "choice": "clean",
        "flagged": [False, True],
        "selected_plan": "no_op",
        "screen_choice": "no_op",
        "abstain": True,
        "reasons": ["insufficient_success"],
        "total_interval": [200, 400],
        "joint_total_interval": [150, 450],
        "gain_interval": [-100, 100],
        "joint_gain_interval": [-150, 150],
    }
    r = {"forecast": f, "calibrated": c}
    metrics = score(r, y)
    assert metrics["regret"] == 0 and metrics["screen_regret"] == 50
    assert metrics["top_success"] == 1 and metrics["screen_gain"] == 0
    assert metrics["cal_brier_p_success"] == pytest.approx(0.16)
    assert screen([{**r, "metrics": metrics}])["success"] is None
    with pytest.raises(ValueError):
        score({**r, "calibrated": {**c, "flagged": [False, False]}}, y)


def test_interval_score_penalizes_width_and_misses_and_resampling_pairs_sites() -> None:
    m = interval_metrics(np.asarray([10.0, 20.0, 30.0]), 10, 20)
    assert m["coverage"] == pytest.approx(2 / 3) and m["first"] == 1
    assert m["score"] == pytest.approx(10 + 100 / 3)
    assert paired([0.0, 0.0, 0.0])["site_bootstrap95"] == [0.0, 0.0]
    assert paired([-1.0, 2.0, 0.0])["lower_sites"] == 1


@pytest.mark.parametrize("flag", [False, True])
def test_cold_start_withholds_unsupported_calibration_and_preserves_alert(
    flag: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.adaptive_replay import decide
    from scripts.selection_pool import Pool

    v = view(1)
    v.samples = 32
    monkeypatch.setattr(
        v,
        "predict",
        lambda *a, **kw: {"choice": "clean", "plans": v.names, "flagged": [False, flag]},
        raising=False,
    )
    gates = {
        k: gate.fit([(v, np.ones((32, 2, 3)))], adaptive=k == "adaptive")
        for k in ("fixed", "adaptive")
    }
    pool = cast(
        Pool,
        SimpleNamespace(
            info={"cold_start": True, "bundle": "a", "at": "2026-11-30"}, view=lambda h: v
        ),
    )
    selector = {"bundle": "a", "available_at": "2026-11-20", "gates": {"H4": gates}}
    result = decide(pool, selector, "H4")
    assert result["explanation"]["applied"] is False
    for arm in result["arms"].values():
        c = arm["calibrated"]
        assert arm["weights"] == [1, 0, 0]
        assert c["abstain"] and c["reasons"] == ["cold_start"]
        assert c["requires_review"] == flag
        assert "p_success" not in c and "total_interval" not in c
    with pytest.raises(ValueError):
        decide(pool, {**selector, "bundle": "other"}, "H4")


def test_anchor_sensitivity_resamples_one_per_site_and_uses_rank_twenty() -> None:
    from scripts.check_selection import vary

    # Each site has a constant nonconformity score, so resampling cannot change the rank.
    cal = [(0.0, 1.0, np.full(32, float(i + 1))) for i in range(24) for _ in range(3)]
    result = vary(cal, [(0.0, 1.0, np.asarray([20.0, 21.0]))])
    assert result["expansion"] == [19.0] * 3
    assert result["coverage"] == [0.5] * 3
    assert result["interval_score"] == [25.0] * 3


def test_menu_audit_separates_missed_alternatives_and_different_passing_plans() -> None:
    from scripts.check_selection import menu_audit

    cal = {
        "p_success": [0.0, 0.64, 0.65],
        "p_loss60": [0.0, 0.0, 0.20],
        "abstain": True,
        "screen_choice": "no_op",
    }
    arm = {"forecast": {"plans": ["no_op", "A", "B"]}, "calibrated": cal}
    report = menu_audit(
        [
            {
                "arms": {"adaptive": arm},
                "control": {"p_success": [0.0, 0.7, 0.9], "p_loss60": [0.0, 0.0, 0.21]},
            }
        ]
    )
    assert report["any_predicted"] == report["any_empirical"] == 1
    assert report["additional_reviews_if_all_plans_screened"] == 1
    assert report["any_same_plan"] == report["retained_passing_empirically"] == 0
