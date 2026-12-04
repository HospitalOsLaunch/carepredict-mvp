import json
import math

import numpy as np
import pytest

from scripts.shift16_cal import MIN_SITES, REGIMES, Row, apply, fit


def _panel() -> list[Row]:
    return [
        {
            "site": 16100 + i,
            "regime": g,
            "draw": d,
            "end": 8,
            "tick": 3,
            "prior": 0,
            "success": d / 4,
            "loss": (3 - d) / 4,
            "won": d >= 2,
            "harmed": d == 0,
        }
        for i in range(MIN_SITES)
        for g in REGIMES
        for d in range(4)
    ]


def test_deterministic_serialization_monotonicity_and_extreme_predictions() -> None:
    rows = _panel()
    model = json.loads(json.dumps(fit(rows, 8, 3), allow_nan=False))
    assert model == fit(rows[::-1], 8, 3)
    values = []
    for p in np.linspace(0, 1, 51):
        pair = apply(model, p, 1 - p)
        assert pair is not None
        success, loss = pair
        assert 0 < success < 1 and 0 < loss < 1 and success + loss <= 1
        values.append(pair)
    change = np.diff(values, axis=0)
    assert (change[:, 0] >= 0).all() and (change[:, 1] <= 0).all()
    assert values[-1][0] > values[0][0]


def test_smallest_regime_support_controls_abstention_even_with_many_draws() -> None:
    assert apply(fit([], 8, 3), 1, 0) is None
    rows = _panel()
    short = [r for r in rows if not (r["site"] == 16100 and r["regime"] == "neutral")]
    repeated = [{**r, "draw": 4 * k + r["draw"]} for r in short for k in range(12)]
    model = fit(repeated, 8, 3)
    assert model["strata"]["first"]["sites"]["neutral"] == MIN_SITES - 1
    assert apply(model, 0.9, 0.1) is None
    supported = fit(rows, 8, 3)
    assert apply(supported, 0.9, 0.1) is not None
    assert apply(supported, 0.9, 0.1, prior=1) is None


def test_repeated_draws_do_not_reweight_site() -> None:
    rows = [{**r, "won": False, "harmed": True} if r["site"] == 16100 else r for r in _panel()]
    extra = [
        {**r, "draw": 4 * k + r["draw"]} for r in rows if r["site"] == 16100 for k in range(1, 41)
    ]
    a = apply(fit(rows, 8, 3), 0.75, 0.15)
    b = apply(fit(rows + extra, 8, 3), 0.75, 0.15)
    assert a is not None and b is not None
    np.testing.assert_allclose(a, b, atol=1e-7)


def test_adverse_regime_and_prior_interventions_affect_predictions() -> None:
    base = _panel()
    later = [
        {
            **r,
            "draw": r["draw"] + 4,
            "prior": 1,
            "won": False if r["regime"] == "reversed" else r["won"],
            "harmed": True if r["regime"] == "reversed" else r["harmed"],
        }
        for r in base
    ]
    model = fit(base + later, 8, 3)
    first = apply(model, 0.75, 0)
    revised = apply(model, 0.75, 0, prior=1)
    assert first is not None and revised is not None
    assert first == apply(fit(base, 8, 3), 0.75, 0)
    assert revised == apply(model, 0.75, 0, prior=2)
    assert revised == apply(model, 0.75, 0, prior=3)
    assert first[0] > revised[0] and first[1] < revised[1]


def test_decision_envelope_is_coherent_and_preserves_worst_loss() -> None:
    model = fit(_panel(), 8, 3)
    maps = model["strata"]["first"]["maps"]
    for g in REGIMES:
        maps[g] = [[0, math.log(4)], [0, math.log(3) if g == "stable" else 0]]
    assert apply(model, 0.7, 0.1) == pytest.approx((0.25, 0.75))
    maps["neutral"][0][1] = -math.log(9)
    assert apply(model, 0.7, 0.1) == pytest.approx((0.1, 0.75))
    maps["reversed"][1][0] = -1
    with pytest.raises(ValueError, match="monotone"):
        apply(model, 0.7, 0.1)


@pytest.mark.parametrize(
    "change",
    [
        {"site": 16200},
        {"site": 16099},
        {"tick": 4},
        {"end": 16},
        {"draw": True},
        {"prior": 4},
        {"regime": "unknown"},
        {"loss": float("nan")},
        {"success": 1.1},
        {"loss": 1, "success": 1},
        {"won": True, "harmed": True},
        {"won": 1},
    ],
)
def test_invalid_nomination_rejected_even_without_support(change: Row) -> None:
    with pytest.raises(ValueError):
        fit([{**_panel()[0], **change}], 8, 3)


def test_reject_duplicate_nominations_and_impossible_clocks() -> None:
    row = _panel()[0]
    with pytest.raises(ValueError, match="Duplicate"):
        fit([row, {**row, "prior": 1}], 8, 3)
    with pytest.raises(ValueError):
        fit([], 8, 8)
    with pytest.raises(ValueError):
        apply(fit([], 8, 0), 0, 0, prior=1)
