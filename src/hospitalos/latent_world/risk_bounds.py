"""Fixed-sample Monte Carlo uncertainty, conditional on the simulated law."""

from __future__ import annotations

import math
from numbers import Integral
from typing import Any

from scipy.special import betainccinv  # type: ignore[import-untyped]

BULLETIN_ALPHA = 0.05


def _count(value: int) -> bool:
    return isinstance(value, Integral) and not isinstance(value, bool)


def upper_bound(k: int, n: int, alpha: float) -> float:
    """One-sided exact Clopper–Pearson upper limit for n iid Bernoulli trials.

    alpha is the error allocated to this test, not its risk tolerance. Invert
    the *upper* beta tail to avoid losing small alpha in the subtraction 1-alpha.
    """
    if not _count(n) or not _count(k) or n <= 0 or not 0 <= k <= n:
        raise ValueError("Require integer counts 0 <= k <= n with n > 0")
    if not 0 < alpha < 1:
        raise ValueError("Require 0 < alpha < 1")
    if k == n:
        return 1.0
    if k == 0:
        return -math.expm1(math.log(alpha) / n)
    upper = float(betainccinv(k + 1, n - k, alpha))
    if not 0 < upper <= 1:
        raise ValueError("Invalid binomial upper limit")
    return upper


def bulletin_risk(
    k: int,
    n: int,
    *,
    comparisons: int,
    tolerance: float,
    same_plan: bool,
    mean_above_limit: bool,
) -> dict[str, Any]:
    """Qualify the tail only. Keep the observed mean check explicitly separate."""
    if not _count(comparisons) or comparisons < 0 or not 0 <= tolerance <= 1:
        raise ValueError("Invalid comparison family or tolerance")
    if same_plan:
        # Only the identity of the two plans proves this, never a sample of zeros.
        if not _count(n) or not _count(k) or n <= 0 or k != 0 or mean_above_limit:
            raise ValueError("Inconsistent self comparison")
        upper = 0.0
        qualification = "structural_zero"
    else:
        if not comparisons:
            raise ValueError("Missing non-identity comparisons")
        upper = upper_bound(k, n, BULLETIN_ALPHA / comparisons)
        if k / n > tolerance:
            qualification = "observed_above_limit"
        elif upper <= tolerance:
            qualification = "within_bound"
        else:
            qualification = "insufficient_evidence"
    return {
        "samples": n,
        "exceedances": k,
        "upper_probability_bound": upper,
        "qualification": qualification,
        "mean_above_limit": mean_above_limit,
    }
