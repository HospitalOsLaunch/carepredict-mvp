from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world.risk_bounds import bulletin_risk, upper_bound


def test_zero_exceedances_and_simultaneous_cost() -> None:
    assert upper_bound(0, 8, 0.05) == pytest.approx(0.312343978)
    assert upper_bound(0, 64, 0.05) == pytest.approx(0.0457297)
    assert upper_bound(0, 64, 0.05 / 40) == pytest.approx(0.09918, abs=0.00001)
    for divisor, minimum in [(1, 59), (16, 113), (40, 131), (64, 140), (2560, 212)]:
        alpha = 0.05 / divisor
        assert upper_bound(0, minimum, alpha) <= 0.05 < upper_bound(0, minimum - 1, alpha)


@pytest.mark.parametrize("alpha", [0.05, 0.05 / 320, 1e-18])
def test_exact_upper_tail_and_order(alpha: float) -> None:
    n = 64
    bounds = [upper_bound(k, n, alpha) for k in range(n + 1)]
    assert bounds == sorted(bounds)
    assert bounds[-1] == 1.0
    # A discrete tail can round all the way to 1 near the right endpoint.
    for k in (0, 1, 3, 17, 32):
        assert binom.cdf(k, n, bounds[k]) == pytest.approx(alpha, rel=1e-9, abs=0)


@pytest.mark.parametrize(
    ("k", "n", "alpha"),
    [
        (-1, 8, 0.05),
        (9, 8, 0.05),
        (0, 0, 0.05),
        (True, 8, 0.05),
        (0, 8, 0),
        (0, 8, 1),
        (0, 8, math.nan),
    ],
)
def test_invalid_experiment(k: int, n: int, alpha: float) -> None:
    with pytest.raises(ValueError):
        upper_bound(k, n, alpha)


def test_exact_coverage_including_selection_near_threshold() -> None:
    # Two claims, arbitrary dependence. Sum their marginal false-pass probabilities.
    n, m = 128, 2
    tolerance = 0.05
    accepted = [k for k in range(n + 1) if upper_bound(k, n, 0.05 / m) <= tolerance]
    assert accepted
    for p in (np.nextafter(tolerance, 1.0), 0.06, 0.1):
        assert m * binom.cdf(max(accepted), n, p) <= 0.05


def test_no_rounding_before_deciding_or_claiming_structural_identity() -> None:
    def status(k: int, target: float, *, identity: bool = False) -> str:
        return str(
            bulletin_risk(
                k,
                64,
                comparisons=0 if identity else 1,
                tolerance=target,
                same_plan=identity,
                mean_above_limit=False,
            )["qualification"]
        )

    limit = upper_bound(0, 64, 0.05)
    assert status(0, limit) == "within_bound"
    assert status(0, math.nextafter(limit, 0)) == "insufficient_evidence"
    assert status(0, 0.0) == "insufficient_evidence"
    assert status(0, 0.0, identity=True) == "structural_zero"
    assert status(1, 1 / 64) == "insufficient_evidence"
    assert status(1, 0.0) == "observed_above_limit"
    assert status(64, 1.0) == "within_bound"
    with pytest.raises(ValueError):
        status(1, 0.0, identity=True)
