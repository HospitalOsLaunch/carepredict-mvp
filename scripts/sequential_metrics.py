"""Paired, descriptive metrics for complete synthetic guards and their passive tails.

Each arm must cover the same (site, episode, mechanism, pressure) panel and use
the same unit ordering. Shared identities do not by themselves prove common
initial states or exogenous randomness; the experiment runner owns that contract.
All uncertainty resamples sites, preserving within-site episodes and arm pairing.
These intervals are descriptive diagnostics, with no qualification threshold,
multiple-comparison guarantee, causal validation, or oracle-regret interpretation.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from itertools import combinations
from numbers import Integral, Real
from typing import Any

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float64]
PairKey = tuple[int, int, str, str]
REFERENCE = "maintain"
WHOLE_GUARD_LOSS_THRESHOLD = 60.0
COUNTS = (
    "interventions",
    "nominations",
    "qualified_nominations",
    "calibration_ready",
    "verification_attempts",
    "verification_passed",
    "local_harm_executed",
    "later_nominations",
    "later_calibration_ready",
)
METRICS = (
    "gain_guard_patient_minutes",
    "gain_tail_patient_minutes",
    "gain_total_patient_minutes",
    "whole_guard_loss_fraction",
    "whole_guard_plus_tail_loss_fraction",
    "mean_worst_unit_delta_guard_patient_minutes",
    "mean_worst_unit_delta_total_patient_minutes",
    "guards_with_intervention_fraction",
    *COUNTS,
)


def _integer(value: int, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _nonnegative(value: float, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be finite and nonnegative, not a boolean")
    return float(value)


def _name(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _vector(value: object, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f"{name} must be a nonempty JSON array")
    return [_nonnegative(item, name) for item in value]


def _rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[PairKey, dict[str, Any]]]:
    if not rows:
        raise ValueError("A paired summary needs complete guard rows")
    grouped: dict[str, dict[PairKey, dict[str, Any]]] = {}
    for raw in rows:
        try:
            site = _integer(raw["site"], "site")
            episode = _integer(raw["episode"], "episode")
            mechanism = _name(raw["mechanism"], "mechanism")
            pressure = _name(raw["pressure"], "pressure")
            arm = _name(raw["arm"], "arm")
            guard = _vector(raw["guard_wait_by_unit"], "guard_wait_by_unit")
            tail = _vector(raw["tail_wait_by_unit"], "tail_wait_by_unit")
        except KeyError as error:
            raise ValueError("Missing paired identity or measured outcome vector") from error
        if len(guard) != len(tail):
            raise ValueError("Guard and tail must cover the same ordered units")
        counts = {name: _integer(raw.get(name, 0), name) for name in COUNTS}
        for numerator, denominator in (
            ("interventions", "nominations"),
            ("qualified_nominations", "nominations"),
            ("calibration_ready", "nominations"),
            ("verification_attempts", "nominations"),
            ("verification_passed", "verification_attempts"),
            ("local_harm_executed", "interventions"),
            ("later_nominations", "nominations"),
            ("later_calibration_ready", "later_nominations"),
        ):
            if counts[numerator] > counts[denominator]:
                raise ValueError(f"{numerator} cannot exceed {denominator}")
        metrics = {
            name: None if raw.get(name) is None else _nonnegative(raw[name], name)
            for name in ("alpha_spent", "physics_max_error")
        }
        if metrics["alpha_spent"] is not None and metrics["alpha_spent"] > 1:
            raise ValueError("alpha_spent is an error allocation, bounded by one")
        durations = {
            name: None if raw.get(name) is None else _integer(raw[name], name, minimum)
            for name, minimum in (("guard_minutes", 1), ("tail_minutes", 0))
        }
        key = site, episode, mechanism, pressure
        arm_rows = grouped.setdefault(arm, {})
        if key in arm_rows:
            raise ValueError("Duplicate arm and paired episode identity")
        arm_rows[key] = {
            "guard": guard,
            "tail": tail,
            **counts,
            **metrics,
            **durations,
            "defaulted_counts": [name for name in COUNTS if name not in raw],
        }
    if REFERENCE not in grouped:
        raise ValueError("The maintain arm is required as the paired reference")
    panel = set(grouped[REFERENCE])
    for arm, episodes in grouped.items():
        if set(episodes) != panel:
            raise ValueError(f"Arm {arm} does not cover the complete paired reference panel")
        for key, row in episodes.items():
            if len(row["guard"]) != len(grouped[REFERENCE][key]["guard"]):
                raise ValueError("Paired arms must have the same unit dimensions")
    all_rows = [row for episodes in grouped.values() for row in episodes.values()]
    for name in ("guard_minutes", "tail_minutes"):
        declared = [row[name] for row in all_rows if row[name] is not None]
        if declared and len(declared) != len(all_rows):
            raise ValueError("Duration metadata must cover every arm and paired episode")
        if len(set(declared)) > 1:
            raise ValueError("Observation durations must agree across arms and sites")
    return grouped


def _site_values(
    episodes: dict[PairKey, dict[str, Any]],
    reference: dict[PairKey, dict[str, Any]],
    sites: list[int],
) -> tuple[Array, list[float], list[float]]:
    strata: dict[int, dict[tuple[str, str], list[list[float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    worst_guard: list[float] = []
    worst_total: list[float] = []
    for key, row in episodes.items():
        baseline = reference[key]
        delta_guard = np.asarray(row["guard"]) - baseline["guard"]
        delta_tail = np.asarray(row["tail"]) - baseline["tail"]
        delta_total = delta_guard + delta_tail
        guard_max, total_max = float(delta_guard.max()), float(delta_total.max())
        worst_guard.append(guard_max)
        worst_total.append(total_max)
        values = [
            -float(delta_guard.sum()),
            -float(delta_tail.sum()),
            -float(delta_total.sum()),
            float(guard_max > WHOLE_GUARD_LOSS_THRESHOLD),
            float(total_max > WHOLE_GUARD_LOSS_THRESHOLD),
            guard_max,
            total_max,
            float(row["interventions"] > 0),
            *(float(row[name]) for name in COUNTS),
        ]
        strata[key[0]][(key[2], key[3])].append(values)
    # Equal weight per site, then per observed mechanism/pressure cell within
    # that site, then per episode. Branch/episode replication cannot add site mass.
    matrix = np.asarray(
        [
            np.mean([np.mean(values, axis=0) for values in strata[site].values()], axis=0)
            for site in sites
        ],
        dtype=float,
    )
    return matrix, worst_guard, worst_total


def _estimate(
    values: Array, draws: NDArray[np.int64], *, event_metric: bool = False
) -> dict[str, Any]:
    estimate = float(values.mean())
    if len(values) < 2:
        return {"estimate": estimate, "ci95": None, "interval_reason": "fewer_than_two_sites"}
    if event_metric and np.all(values == values[0]):
        return {
            "estimate": estimate,
            "ci95": None,
            "interval_reason": "constant_site_event_metric_bootstrap_cannot_bound_unseen_risk",
        }
    bootstrap = values[draws].mean(axis=1)
    low, high = np.quantile(bootstrap, [0.025, 0.975])
    return {"estimate": estimate, "ci95": [float(low), float(high)]}


def _ratio(numerator: Array, denominator: Array, draws: NDArray[np.int64]) -> dict[str, Any]:
    den = float(denominator.mean())
    if den == 0:
        return {"estimate": None, "ci95": None, "interval_reason": "no_denominator_events"}
    estimate = float(numerator.mean()) / den
    if len(numerator) < 2:
        return {"estimate": estimate, "ci95": None, "interval_reason": "fewer_than_two_sites"}
    valid_sites = denominator > 0
    site_rates = numerator[valid_sites] / denominator[valid_sites]
    if np.all(site_rates == site_rates[0]):
        return {
            "estimate": estimate,
            "ci95": None,
            "interval_reason": "constant_site_event_fraction_bootstrap_cannot_bound_unseen_risk",
        }
    denominators = denominator[draws].mean(axis=1)
    if (denominators == 0).any():
        return {
            "estimate": estimate,
            "ci95": None,
            "interval_reason": "some_site_bootstraps_have_no_denominator_events",
        }
    values = numerator[draws].mean(axis=1) / denominators
    low, high = np.quantile(values, [0.025, 0.975])
    return {"estimate": estimate, "ci95": [float(low), float(high)]}


def summarize(
    rows: Sequence[Mapping[str, Any]],
    *,
    bootstrap_seed: int = 20261207,
    bootstrap_replicates: int = 1000,
) -> dict[str, Any]:
    """Return JSON-ready paired gains, complete-guard losses and descriptive CIs.

    A gain is reference waiting minus arm waiting, in patient-minutes. Whole-guard
    loss means any unit accumulates >60 additional patient-minutes versus maintain
    over the supplied guard; the guard-plus-tail event includes its supplied tail.
    These are different estimands from local H4 counterfactual losses at a review.
    Missing optional counters default to zero and are disclosed. Missing physical
    diagnostics/error allocations remain unmeasured, never silently zero.
    """
    seed = _integer(bootstrap_seed, "bootstrap_seed")
    repeats = _integer(bootstrap_replicates, "bootstrap_replicates", 100)
    grouped = _rows(rows)
    arms = [REFERENCE, *(arm for arm in grouped if arm != REFERENCE)]
    reference = grouped[REFERENCE]
    first_reference = next(iter(reference.values()))
    guard_minutes = first_reference["guard_minutes"]
    tail_minutes = first_reference["tail_minutes"]
    sites = sorted({key[0] for key in reference})
    draws = np.random.default_rng(seed).integers(0, len(sites), size=(repeats, len(sites)))
    index = {name: position for position, name in enumerate(METRICS)}
    matrices: dict[str, Array] = {}
    summaries: dict[str, Any] = {}
    for arm in arms:
        matrix, worst_guard, worst_total = _site_values(grouped[arm], reference, sites)
        matrices[arm] = matrix
        estimates = {
            name: _estimate(matrix[:, i], draws, event_metric=name.endswith("_fraction"))
            for name, i in index.items()
        }
        ratios = {}
        for name, numerator, denominator in (
            ("intervention_fraction_of_nominations", "interventions", "nominations"),
            ("qualified_fraction_of_nominations", "qualified_nominations", "nominations"),
            ("calibration_support_all_nominations", "calibration_ready", "nominations"),
            ("calibration_support_after_action", "later_calibration_ready", "later_nominations"),
            ("verification_pass_fraction", "verification_passed", "verification_attempts"),
            (
                "local_harm_fraction_of_executed_interventions",
                "local_harm_executed",
                "interventions",
            ),
        ):
            ratios[name] = _ratio(matrix[:, index[numerator]], matrix[:, index[denominator]], draws)
        physical = [
            row["physics_max_error"]
            for row in grouped[arm].values()
            if row["physics_max_error"] is not None
        ]
        allocations = [
            row["alpha_spent"] for row in grouped[arm].values() if row["alpha_spent"] is not None
        ]
        summaries[arm] = {
            "estimates": estimates,
            "rates": ratios,
            "observed_counts": {
                name: sum(row[name] for row in grouped[arm].values()) for name in COUNTS
            },
            "worst_observed_unit_delta_guard_patient_minutes": max(worst_guard),
            "worst_observed_unit_delta_total_patient_minutes": max(worst_total),
            "max_measured_physics_error": max(physical) if physical else None,
            "n_physics_measured_guards": len(physical),
            "max_alpha_spent_per_guard": max(allocations) if allocations else None,
            "n_alpha_measured_guards": len(allocations),
            "defaulted_counter_fields": sorted(
                {name for row in grouped[arm].values() for name in row["defaulted_counts"]}
            ),
            "site_estimates": [
                {"site": site, **{name: float(matrix[i, j]) for name, j in index.items()}}
                for i, site in enumerate(sites)
            ],
        }
    comparisons: dict[str, Any] = {}
    for earlier, later in combinations(arms, 2):
        changes = matrices[later] - matrices[earlier]
        comparisons[f"{later}_vs_{earlier}"] = {
            "reference_arm": earlier,
            "challenger_arm": later,
            "gain_guard_patient_minutes": _estimate(changes[:, index[METRICS[0]]], draws),
            "gain_tail_patient_minutes": _estimate(changes[:, index[METRICS[1]]], draws),
            "gain_total_patient_minutes": _estimate(changes[:, index[METRICS[2]]], draws),
            "whole_guard_loss_fraction_change_vs_maintain": _estimate(
                changes[:, index["whole_guard_loss_fraction"]], draws, event_metric=True
            ),
            "whole_guard_plus_tail_loss_fraction_change_vs_maintain": _estimate(
                changes[:, index["whole_guard_plus_tail_loss_fraction"]], draws, event_metric=True
            ),
            "interventions_per_guard_change": _estimate(changes[:, index["interventions"]], draws),
        }
    return {
        "schema": "hospitalos.sequential-metrics.descriptive.v1",
        "reference_arm": REFERENCE,
        "n_sites": len(sites),
        "n_paired_guards_per_arm": len(reference),
        "weighting": "equal_site_then_equal_mechanism_pressure_cell_then_equal_episode",
        "observation_window": {
            "guard_minutes": guard_minutes,
            "tail_minutes": tail_minutes,
            "total_minutes": (
                guard_minutes + tail_minutes
                if guard_minutes is not None and tail_minutes is not None
                else None
            ),
            "guard_scope": "supplied_guard" if guard_minutes is None else "declared_guard_duration",
            "tail_scope": "supplied_tail"
            if tail_minutes is None
            else "declared_passive_tail_duration",
        },
        "whole_guard_loss_definition": {
            "reference": REFERENCE,
            "threshold_patient_minutes_per_unit": 60.0,
            "guard_minutes": guard_minutes,
            "passive_tail_minutes": tail_minutes,
            "guard_scope": "supplied_guard" if guard_minutes is None else "declared_guard_duration",
            "comparison": "strictly_greater",
            "event": "any_unit_has_additional_cumulative_waiting_above_threshold",
            "distinct_from": "local_H4_counterfactual_harm_at_a_review",
        },
        "uncertainty": {
            "method": "paired_site_cluster_percentile_bootstrap",
            "replicates": repeats,
            "seed": seed,
            "nominal_interval": 0.95,
            "interpretation": "descriptive_few_site_diagnostic_not_policy_qualification",
            "multiple_comparison_adjustment": False,
        },
        "arms": summaries,
        "paired_comparisons": comparisons,
    }
