"""Experimental calibration from outcome-blind synthetic exploration.

Fit separate monotone maps for review tick, first/later decision, and generator
mechanism. The mechanism is evaluator-only: application accepts just the two raw
scores and the observable decision clock. It returns an explicitly equal-weight
mixture prediction and a separate conservative envelope, never a confidence bound.

This is not a reproduction or promotion of MAIN-H4-16. The collection-policy label
is a provenance assertion: the runner must actually advance exploration without
using calibration outcomes. Group cross-fitting holds out whole sites/trajectories;
it diagnoses prediction on that exploratory distribution, not a deployed policy.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from numbers import Integral, Real
from typing import Any

import numpy as np
from scipy.special import expit  # type: ignore[import-untyped]

from hospitalos.latent_world.sequential_risk import content_hash
from scripts.shift16_cal import EPS, RIDGE, _maps

SCHEMA = "hospitalos.sequential-calibration.experimental.v1"
COLLECTION_POLICY = "outcome_blind_exploration_v1"
MECHANISMS = ("standard", "neutral", "reversed")
MIN_SITES = 6


def _integer(value: int, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _probability(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not math.isfinite(value)
        or not 0 <= value <= 1
    ):
        raise ValueError("Expected a finite probability, not a boolean")
    return float(value)


def _clock(tick: int, prior_actions: int) -> tuple[int, int]:
    tick = _integer(tick, "tick")
    prior = _integer(prior_actions, "prior_actions")
    if tick >= 16 or prior > tick:
        raise ValueError("Decision clock requires 0 <= prior_actions <= tick < 16")
    return tick, prior


def _raw_pair(success: float, loss: float) -> tuple[float, float]:
    pair = _probability(success), _probability(loss)
    if sum(pair) > 1 + 1e-12:
        raise ValueError("Raw success and loss describe mutually exclusive events")
    return pair


@dataclass(frozen=True)
class NominationCase:
    site: int
    parent_id: str
    tick: int
    prior_actions: int
    mechanism: str
    raw_success: float
    raw_loss: float
    won: bool
    harmed: bool
    collection_policy: str = COLLECTION_POLICY

    def __post_init__(self) -> None:
        site = _integer(self.site, "site")
        tick, prior = _clock(self.tick, self.prior_actions)
        if (
            not isinstance(self.parent_id, str)
            or not self.parent_id
            or self.parent_id != self.parent_id.strip()
        ):
            raise ValueError("parent_id must be a nonempty global episode identity")
        if self.mechanism not in MECHANISMS or self.collection_policy != COLLECTION_POLICY:
            raise ValueError("Unknown mechanism or non-outcome-blind collection policy")
        if (
            type(self.won) is not bool
            or type(self.harmed) is not bool
            or (self.won and self.harmed)
        ):
            raise ValueError("Targets must be mutually exclusive explicit booleans")
        success, loss = _raw_pair(self.raw_success, self.raw_loss)
        for key, value in (
            ("site", site),
            ("tick", tick),
            ("prior_actions", prior),
            ("raw_success", success),
            ("raw_loss", loss),
        ):
            object.__setattr__(self, key, value)

    @property
    def case_hash(self) -> str:
        return content_hash(asdict(self))

    @property
    def parent_hash(self) -> str:
        return content_hash([self.site, self.parent_id])


def _rows(rows: Sequence[NominationCase]) -> tuple[NominationCase, ...]:
    result = tuple(rows)
    if not result or any(not isinstance(row, NominationCase) for row in result):
        raise ValueError("Calibration requires nonempty NominationCase rows")
    seen = set()
    parents: dict[str, int] = {}
    for row in result:
        key = row.site, row.parent_id, row.tick, row.mechanism
        if key in seen:
            raise ValueError("Duplicate parent/tick/mechanism nomination or alternative branch")
        seen.add(key)
        if parents.setdefault(row.parent_id, row.site) != row.site:
            raise ValueError("A parent episode cannot belong to multiple sites")
    return tuple(sorted(result, key=lambda row: (row.site, row.parent_id, row.tick, row.mechanism)))


def _stratum(tick: int, prior_actions: int) -> str:
    return f"{'later' if prior_actions else 'first'}:{tick}"


def freeze_calibration(
    rows: Sequence[NominationCase], min_sites: int = MIN_SITES
) -> dict[str, Any]:
    """Freeze plain JSON coefficients/provenance; unsupported strata have no maps.

    Six distinct sites per mechanism is an exploratory support floor, not a
    statistical sufficiency theorem. Extra branches at one site cannot meet it.
    """
    cases = _rows(rows)
    minimum = _integer(min_sites, "min_sites", MIN_SITES)
    groups: dict[str, dict[str, list[NominationCase]]] = {}
    for row in cases:
        key = _stratum(row.tick, row.prior_actions)
        groups.setdefault(key, {mechanism: [] for mechanism in MECHANISMS})[row.mechanism].append(
            row
        )
    strata: dict[str, Any] = {}
    for key, mechanism_groups in sorted(groups.items()):
        site_ids = {
            mechanism: sorted({row.site for row in subgroup})
            for mechanism, subgroup in mechanism_groups.items()
        }
        ready = all(len(ids) >= minimum for ids in site_ids.values())
        maps: dict[str, Any] = {}
        if ready:
            for mechanism, subgroup in mechanism_groups.items():
                # The existing optimizer uses equal total weight per site. Within
                # a tick/mechanism each parent contributes at most one nomination.
                maps[mechanism] = _maps(
                    [
                        {
                            "site": row.site,
                            "success": row.raw_success,
                            "loss": row.raw_loss,
                            "won": row.won,
                            "harmed": row.harmed,
                        }
                        for row in subgroup
                    ]
                )
        strata[key] = {
            "ready": ready,
            "reason": "supported" if ready else "insufficient_distinct_sites_per_mechanism",
            "site_ids": site_ids,
            "counts": {mechanism: len(group) for mechanism, group in mechanism_groups.items()},
            "maps": maps,
        }
    model: dict[str, Any] = {
        "schema": SCHEMA,
        "collection_policy": COLLECTION_POLICY,
        "min_sites": minimum,
        "mechanisms": list(MECHANISMS),
        "mixture_weights": dict.fromkeys(MECHANISMS, 1 / 3),
        "predictive_estimand": "equal_mechanism_mixture_at_fixed_raw_scores",
        "coherence_rule": "clip_success_to_one_minus_loss_before_mixture",
        "probability_clip": EPS,
        "ridge": RIDGE,
        "training_site_ids": sorted({row.site for row in cases}),
        "training_parent_hashes": sorted({row.parent_hash for row in cases}),
        "training_case_hashes": [row.case_hash for row in cases],
        "strata": strata,
        "qualification": "experimental_prediction_diagnostic_only",
    }
    return {**model, "model_hash": content_hash(model)}


def _validate_model(model: dict[str, Any]) -> None:
    if (
        model.get("schema") != SCHEMA
        or model.get("collection_policy") != COLLECTION_POLICY
        or model.get("mechanisms") != list(MECHANISMS)
        or model.get("mixture_weights") != dict.fromkeys(MECHANISMS, 1 / 3)
        or model.get("probability_clip") != EPS
        or model.get("ridge") != RIDGE
        or model.get("coherence_rule") != "clip_success_to_one_minus_loss_before_mixture"
        or model.get("predictive_estimand") != "equal_mechanism_mixture_at_fixed_raw_scores"
        or model.get("qualification") != "experimental_prediction_diagnostic_only"
    ):
        raise ValueError("Unknown experimental calibration contract")
    if model.get("model_hash") != content_hash(
        {k: v for k, v in model.items() if k != "model_hash"}
    ):
        raise ValueError("Calibration artifact content hash changed")
    _integer(model["min_sites"], "min_sites", MIN_SITES)


def apply_calibration(
    model: dict[str, Any], raw_success: float, raw_loss: float, tick: int, prior_actions: int
) -> dict[str, Any]:
    """Use no target or hidden mechanism; missing support yields no probability."""
    _validate_model(model)
    tick, prior = _clock(tick, prior_actions)
    raw = _raw_pair(raw_success, raw_loss)
    group = model["strata"].get(_stratum(tick, prior))
    result: dict[str, Any] = {
        "ready": False,
        "reason": "unseen_decision_stratum",
        "support": dict.fromkeys(MECHANISMS, 0),
        "p_predictive": None,
        "robust_envelope": None,
        "model_hash": model["model_hash"],
        "predictive_estimand": model["predictive_estimand"],
        "qualification": model["qualification"],
    }
    if group is None:
        return result
    training_sites = {_integer(site, "training site") for site in model["training_site_ids"]}
    sites = {
        mechanism: [_integer(site, "support site") for site in group["site_ids"][mechanism]]
        for mechanism in MECHANISMS
    }
    if any(
        len(ids) != len(set(ids))
        or not set(ids) <= training_sites
        or _integer(group["counts"][mechanism], "support count") < len(ids)
        for mechanism, ids in sites.items()
    ):
        raise ValueError("Invalid site support provenance")
    support = {mechanism: len(ids) for mechanism, ids in sites.items()}
    ready = min(support.values()) >= model["min_sites"]
    if group["ready"] is not ready:
        raise ValueError("Readiness does not match distinct-site support")
    result.update(support=support, reason=group["reason"])
    if not ready:
        if group["maps"]:
            raise ValueError("Unsupported stratum must not publish fitted probabilities")
        return result
    coefficients = group["maps"]
    if set(coefficients) != set(MECHANISMS):
        raise ValueError("Missing mechanism calibration maps")
    if any(
        isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value)
        for mechanism in MECHANISMS
        for pair in coefficients[mechanism]
        for value in pair
    ):
        raise ValueError("Calibration coefficients must be finite real numbers")
    ab = np.asarray([coefficients[mechanism] for mechanism in MECHANISMS], dtype=float)
    if ab.shape != (3, 2, 2) or (ab[:, :, 0] < 0).any():
        raise ValueError("Invalid monotone calibration map shape or slopes")
    clipped = np.clip(np.asarray(raw), EPS, 1 - EPS)
    logits = np.log(clipped) - np.log1p(-clipped)
    probabilities = expit(ab[:, :, 0] * logits + ab[:, :, 1])
    # Independently fitted event maps can conflict. Preserve harm and reduce
    # success within each component before taking a coherent mixture/envelope.
    probabilities[:, 0] = np.minimum(probabilities[:, 0], 1 - probabilities[:, 1])
    predictive = probabilities.mean(axis=0)
    result.update(
        ready=True,
        reason="supported",
        p_predictive={"success": float(predictive[0]), "loss": float(predictive[1])},
        robust_envelope={
            "success_lower": float(probabilities[:, 0].min()),
            "loss_upper": float(probabilities[:, 1].max()),
        },
    )
    return result


def crossfit(
    rows: Sequence[NominationCase], folds: int = 3, min_sites: int = MIN_SITES
) -> dict[str, Any]:
    """Whole-site OOF diagnostics, with raw/predictive Brier on one common support.

    Folds are deterministic round-robin assignments of sorted site identities.
    No case, parent trajectory or site from a test fold participates in its fit.
    Robust envelopes deliberately receive no probability-calibration/Brier claim.
    """
    cases = _rows(rows)
    n_folds = _integer(folds, "folds", 2)
    minimum = _integer(min_sites, "min_sites", MIN_SITES)
    sites = sorted({row.site for row in cases})
    if n_folds > len(sites):
        raise ValueError("Every fold needs at least one distinct held-out site")
    fold_by_site = {site: index % n_folds for index, site in enumerate(sites)}
    predictions: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    errors: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
    reasons: Counter[str] = Counter()
    for fold in range(n_folds):
        training = tuple(row for row in cases if fold_by_site[row.site] != fold)
        heldout = tuple(row for row in cases if fold_by_site[row.site] == fold)
        model = freeze_calibration(training, min_sites=minimum)
        train_sites = set(model["training_site_ids"])
        test_sites = {row.site for row in heldout}
        train_parents = set(model["training_parent_hashes"])
        test_parents = {row.parent_hash for row in heldout}
        if train_sites & test_sites or train_parents & test_parents:
            raise ValueError("Cross-fit site or parent overlap")
        audits.append(
            {
                "fold": fold,
                "model_hash": model["model_hash"],
                "training_site_ids": sorted(train_sites),
                "heldout_site_ids": sorted(test_sites),
                "training_parent_hashes": sorted(train_parents),
                "heldout_parent_hashes": sorted(test_parents),
                "training_case_hashes": model["training_case_hashes"],
            }
        )
        for row in heldout:
            prediction = apply_calibration(
                model, row.raw_success, row.raw_loss, row.tick, row.prior_actions
            )
            predictions.append(
                {
                    "case_hash": row.case_hash,
                    "site": row.site,
                    "parent_hash": row.parent_hash,
                    "fold": fold,
                    "tick": row.tick,
                    "prior_actions": row.prior_actions,
                    **prediction,
                }
            )
            if prediction["ready"]:
                p = prediction["p_predictive"]
                errors[row.site].append(
                    (
                        (row.raw_success - row.won) ** 2,
                        (row.raw_loss - row.harmed) ** 2,
                        (p["success"] - row.won) ** 2,
                        (p["loss"] - row.harmed) ** 2,
                    )
                )
            else:
                reasons[prediction["reason"]] += 1
    common = sum(len(values) for values in errors.values())
    brier = None
    if common:
        means = np.mean([np.mean(values, axis=0) for values in errors.values()], axis=0)
        brier = {
            "raw": {"success": float(means[0]), "loss": float(means[1])},
            "p_predictive": {"success": float(means[2]), "loss": float(means[3])},
            "weighting": "equal_site_then_equal_supported_nomination",
            "n_common_nominations": common,
            "n_common_sites": len(errors),
        }
    return {
        "schema": SCHEMA,
        "collection_policy": COLLECTION_POLICY,
        "qualification": "out_of_site_exploratory_diagnostic_not_policy_qualification",
        "folds": audits,
        "predictions": predictions,
        "n_total_nominations": len(cases),
        "n_supported_nominations": common,
        "support_fraction": common / len(cases),
        "unsupported_reasons": dict(reasons),
        "brier_common_support": brier,
    }
