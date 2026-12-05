"""Offline plan comparison under uncertainty about one site's admission correction.

A scale is constant across a trajectory and shared by all competing plans.
Each scale reuses the same physical random tape. Only after simulating feasible
paths do we average their costs, risks and trajectories with the supplied mass.
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import numpy as np

from hospitalos.latent_world.regime import SCALES, Model, frontier, stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, simulate, wait_by_unit
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime import Models
from scripts.regime_replay import Replay


def mass(weights: Sequence[float]) -> Array:
    raw = np.asarray(weights)
    if (
        raw.shape != (len(SCALES),)
        or raw.dtype.kind not in "iuf"
        or any(isinstance(w, (bool, np.bool_)) for w in weights)
    ):
        raise ValueError("Require one numeric probability per scale")
    p = raw.astype(float)
    if not np.isfinite(p).all() or (p < 0).any() or not np.isclose(p.sum(), 1, rtol=0, atol=1e-10):
        raise ValueError("Require finite nonnegative scale probabilities summing to one")
    return np.asarray(p / p.sum())


def quantiles(values: Array, p: Array) -> Array:
    """Lower inverse empirical CDF at 10%, 50%, 90%, across scale and draw.

    Keep every supported scale even when its weight is below one draw. The
    input shape is [scale, draw, ...]. All draws within a scale are equiprobable.
    """
    flat = values.reshape(len(p) * values.shape[1], *values.shape[2:])
    order = np.argsort(flat, axis=0, kind="stable")
    # Accumulate unnormalised weights in extended precision to avoid rounding
    # the cumulative mass below a quantile at an exact draw boundary.
    cumulative = np.cumsum(p[order // values.shape[1]], axis=0, dtype=np.longdouble)
    # Decimal probabilities such as 0.9 and 0.1 need not sum to one in
    # extended precision. Resolve a one-ulp boundary tie toward the lower
    # observed value. This tolerance applies only to quantiles, never alerts.
    cdf = cumulative / cumulative[-1]
    indices = np.stack([(cdf < np.nextafter(q, 0.0)).sum(axis=0) for q in (0.1, 0.5, 0.9)])
    return np.take_along_axis(np.take_along_axis(flat, order, axis=0), indices, axis=0)


@dataclass(frozen=True)
class Component:
    means: Array  # [plan, H8 step, ward, channel]
    waits: dict[str, Array]  # [draw, plan, ward]


class Mixture:
    """One immutable decision snapshot. Reuse physical paths across posterior queries."""

    def __init__(self, req: ScenarioRequest, models: Models):
        if req.origin.at < models.bundle.available_at:
            raise ValueError("Model unavailable at this decision")
        # A caller changing its input between queries cannot mix two versions
        # of a site or a set of weights inside one comparison.
        self._models = deepcopy(models)
        self._runner = Replay(req.model_copy(deep=True), self._models.physical())
        names = self._runner.names
        if not names or names[0] != "no_op" or len(set(names)) != len(names):
            raise ValueError("Require unique plans and maintenance first")
        self._cache: dict[tuple[str, float], Component] = {}

    def _component(self, model: Model, scale: float) -> Component:
        key = (model if scale else "physical", scale)
        if key in self._cache:
            return self._cache[key]
        runner = self._runner
        req = runner.req
        policy = (
            self._models.policy(req, model, scale, "intrashift-" + model)
            if scale
            else runner.physical
        )
        paths = []
        for plan in runner.menu:
            path = simulate(
                req,
                policy.base,
                plan.moves,
                policy.weights,
                runner.tape,
                plan.cleaning,
                allocation=runner.allocations[plan.priority],
                correction=policy.correction,
            )
            check_conservation(req, path)
            paths.append(path)
        result = Component(
            np.stack([path.mean(1) for path in paths]),
            {
                h: np.stack([wait_by_unit(r, path[: r.steps]) for path in paths], axis=1)
                for h, r in runner.horizons.items()
            },
        )
        self._cache[key] = result
        return result

    def compact(
        self, weights: Sequence[float], model: str = "graph", horizon: str = "H8"
    ) -> dict[str, Any]:
        """Comparable summaries for the offline benchmark, in patient-minutes."""
        return self._compare(weights, model, horizon, details=False)

    def predict(
        self, weights: Sequence[float], model: str = "graph", horizon: str = "H8"
    ) -> dict[str, Any]:
        """Include trajectory means, paired changes and a variance decomposition."""
        return self._compare(weights, model, horizon, details=True)

    def _compare(
        self, weights: Sequence[float], model: str, horizon: str, *, details: bool
    ) -> dict[str, Any]:
        if model not in ("graph", "linear") or horizon not in self._runner.horizons:
            raise ValueError("Require graph or linear and H4 or H8")
        kind: Model = "graph" if model == "graph" else "linear"
        req = self._runner.horizons[horizon]
        names = list(self._runner.names)
        units = [w.id for w in req.origin.wards]
        all_mass = mass(weights)
        p = all_mass[all_mass > 0]
        components = [self._component(kind, s) for i, s in enumerate(SCALES) if all_mass[i] > 0]
        waits = np.stack([c.waits[horizon] for c in components])
        delta = waits - waits[:, :, :1]
        total = waits.sum(-1)
        best = total == total.min(axis=2, keepdims=True)
        limits = np.array([req.thresholds[u].max_added_wait_patient_minutes for u in units])
        tolerance = np.array([req.thresholds[u].max_wait_exceedance_probability for u in units])

        def average(x: Array) -> Array:
            # Collapse draws within a scale first. Ties between identical
            # plans and one-hot physical costs then match the original replay.
            return np.asarray(np.tensordot(p, x.mean(axis=1), axes=1))

        def probability(x: Array) -> Array:
            # Small rounding excesses above one must not trigger a unit alert.
            return np.asarray(average(x).clip(0, 1))

        costs = average(waits)
        mean_change = average(delta)
        worse = probability((delta > 0).astype(float))
        over = probability((delta > limits).astype(float))
        flagged_units = (mean_change > limits) | (over > tolerance)
        flagged = flagged_units.any(axis=1)
        expected = costs.sum(axis=1)
        q = quantiles(total, p)
        out: dict[str, Any] = {
            "plans": names,
            "unit_ids": units,
            "predicted_by_unit": costs.tolist(),
            "predicted_worst_unit_change": mean_change.max(axis=1).tolist(),
            "flagged": flagged.tolist(),
            "pareto": frontier(names, costs),
            "choice": names[int(expected.argmin())],
            "restricted_choice": names[int(np.where(flagged, np.inf, expected).argmin())],
            "fallback": "no_op",
            "probability_best": probability(best / best.sum(axis=2, keepdims=True)).tolist(),
            "probability_worse": worse.tolist(),
            "total_p10": q[0].tolist(),
            "total_p50": q[1].tolist(),
            "total_p90": q[2].tolist(),
        }
        if not details:
            return out

        # Law of total variance, separating scale ambiguity from variation
        # across physical futures conditional on each possible scale.
        conditional = total.mean(axis=1)
        within = p @ total.var(axis=1)
        between = p @ ((conditional - expected) ** 2)
        change_q = quantiles(delta, p)
        paired = total - total[:, :, :1]
        paired_q = quantiles(paired, p)
        means = np.tensordot(p, np.stack([c.means[:, : req.steps] for c in components]), axes=1)
        out.update(
            scope="synthetic_development",
            recommendation_status="comparison_only",
            selected_plan="no_op",
            site=req.origin.hospital_id,
            at=stamp(req.origin.at),
            bundle=self._models.key,
            model=kind,
            horizon=horizon,
            scales=list(SCALES),
            weights=all_mass.tolist(),
            draws_per_scale=req.samples,
            expected_total=expected.tolist(),
            mean=means.tolist(),
            mean_change_by_unit=mean_change.tolist(),
            flagged_by_unit=flagged_units.tolist(),
            probability_above_limit=over.tolist(),
            probability_any_unit_worse=probability((delta > 0).any(axis=-1).astype(float)).tolist(),
            probability_total_worse=probability((paired > 0).astype(float)).tolist(),
            change_by_unit_p10=change_q[0].tolist(),
            change_by_unit_p90=change_q[2].tolist(),
            total_change_p10=paired_q[0].tolist(),
            total_change_p50=paired_q[1].tolist(),
            total_change_p90=paired_q[2].tolist(),
            total_variance_within_scale=within.tolist(),
            total_variance_between_scales=between.tolist(),
            total_sd=np.sqrt(within + between).tolist(),
        )
        return out
