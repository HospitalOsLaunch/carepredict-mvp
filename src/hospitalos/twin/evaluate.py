"""Offline evaluation: twin fidelity on held-out real weeks, paired policy comparison,
robustness to misspecified twin hypotheses and alignment with twin counterfactuals."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .calibrate import RecordSet, observed_occupancy
from .contract import PROVENANCES
from .env import DigitalTwin, Policy, TwinConfig, TwinState, counterfactual_returns, usual_practice
from .policy import SoftmaxPolicy, action_types, features

PolicyFactory = Callable[[DigitalTwin], Policy]
METRICS = ("ed_wait_h", "outliers", "cancellations", "surge_bed_h", "aval_bed_h", "expedites")
PROGRAMME = PROVENANCES.index("programme")
# two-sided 97.5 % Student quantiles, df = 1..30
T975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip
# Alternative twin hypotheses: a policy trained under the base twin is re-evaluated under
# each one without retraining (does its benefit survive a wrong action-effect model?).
MISSPECIFICATIONS: dict[str, dict[str, Any]] = {
    "hebergement_couteux": {"outlier_los_factor": 1.4},
    "aval_peu_efficace": {"expedite_success": 0.3, "expedite_hours": 12},
    "aval_tres_efficace": {"expedite_success": 0.9, "expedite_hours": 36},
    "lits_supp_moins_chers": {"w_surge_h": 0.1},
}


def census_trace(twin: DigitalTwin, policy: Policy = usual_practice) -> NDArray[np.int64]:
    """Hourly census per unit over the whole episode (unit x hour)."""
    state = twin.initial_state()
    trace = np.zeros((twin.U, twin.episode.hours), dtype=np.int64)
    while not twin.done(state):
        twin.step(state, policy(state))
        trace[:, state.t - 1] = [len(unit) for unit in state.units]
    return trace


def fidelity(
    records: RecordSet, start_h: int, episode: Episode, config: TwinConfig
) -> dict[str, Any]:
    """Usual-practice replay versus what was observed over the same hours.

    Census: the full observed census (every stay, including those admitted before the
    window). Waiting: observed queue-hours, i.e. the overlap of [arrival, admission) with the
    window, which is exactly what the twin counts."""
    end = start_h + episode.hours
    twin = DigitalTwin(episode, config)
    simulated = census_trace(twin)
    observed = observed_occupancy(records)[:, start_h:end]
    error = np.abs(simulated - observed)
    queue_h = sum(
        max(0, min(r.observed_admission_h, end) - max(r.arrival_h, start_h))
        for r in records.records
        if r.provenance != PROGRAMME
    )
    state = twin.initial_state()
    twin.rollout(state, usual_practice)
    return {
        "census_mae_per_unit_hour": float(error.mean()),
        "census_relative_mae": float(error.sum() / max(observed.sum(), 1)),
        "census_bias": float((simulated - observed).mean()),
        "observed_queue_h": float(queue_h),
        "twin_queue_h": float(state.totals["ed_wait_h"]),
        "queue_ratio_twin_over_observed": (
            float(state.totals["ed_wait_h"] / queue_h) if queue_h else None
        ),
    }


def t_interval(values: NDArray[np.float64]) -> tuple[float | None, float | None]:
    """95 % Student interval of a paired mean (honest for few episodes, unlike a bootstrap)."""
    n = len(values)
    if n < 2:
        return None, None
    quantile = T975[n - 2] if n - 1 <= len(T975) else 1.96
    half = quantile * float(values.std(ddof=1)) / math.sqrt(n)
    return float(values.mean() - half), float(values.mean() + half)


def paired_evaluation(
    episodes: list[Episode],
    policies: Mapping[str, PolicyFactory],
    config: TwinConfig,
    reference: str = "pratique_habituelle",
    baseline: str | None = None,
) -> dict[str, Any]:
    """Each policy on each episode with identical exogenous draws; deltas paired by episode.
    Policies act until the episode's decision end, usual practice runs the tail.

    `baseline` names a second comparator (the strongest simple rule): a learned policy is
    only worth its complexity if its paired delta against that rule excludes zero."""
    totals: dict[str, list[dict[str, float]]] = {name: [] for name in policies}
    for episode in episodes:
        for name, factory in policies.items():
            twin = DigitalTwin(episode, config)
            state = twin.reset()
            twin.rollout(state, factory(twin))
            twin.check(state)
            totals[name].append(state.totals)
    summary: dict[str, Any] = {
        "episodes": len(episodes),
        "reference": reference,
        "baseline": baseline if baseline in totals else None,
        "policies": {},
    }
    for name, rows in totals.items():
        entry: dict[str, Any] = {}
        for metric in (*METRICS, "reward"):
            values = np.asarray([row[metric] for row in rows])
            delta = values - np.asarray([row[metric] for row in totals[reference]])
            entry[metric] = {
                "mean": float(values.mean()),
                "delta_vs_reference": float(delta.mean()),
                "delta_ci95": list(t_interval(delta)),
                "episodes_improved": int(np.sum(delta < 0 if metric != "reward" else delta > 0)),
            }
            if summary["baseline"]:
                versus = values - np.asarray([row[metric] for row in totals[baseline or ""]])
                entry[metric]["delta_vs_baseline"] = float(versus.mean())
                entry[metric]["delta_vs_baseline_ci95"] = list(t_interval(versus))
        summary["policies"][name] = entry
    return summary


def sensitivity(
    episodes: list[Episode],
    policies: Mapping[str, PolicyFactory],
    config: TwinConfig,
    alternatives: Mapping[str, dict[str, Any]] = MISSPECIFICATIONS,
) -> dict[str, Any]:
    """Paired evaluation of fixed policies under each alternative twin hypothesis."""
    return {
        name: {
            "overrides": overrides,
            **paired_evaluation(episodes, policies, replace(config, **overrides)),
        }
        for name, overrides in alternatives.items()
    }


def _ranks(x: NDArray[np.float64]) -> NDArray[np.float64]:
    """Average ranks (ties share the mean of their positions)."""
    order = np.argsort(x, kind="stable")
    ranks = np.empty(len(x))
    ranks[order] = np.arange(len(x), dtype=np.float64)
    for value in np.unique(x):
        tied = x == value
        ranks[tied] = ranks[tied].mean()
    return ranks


def spearman(x: NDArray[np.float64], y: NDArray[np.float64]) -> float | None:
    rx, ry = _ranks(x), _ranks(y)
    if rx.std() == 0 or ry.std() == 0:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


def causal_alignment(
    policy: SoftmaxPolicy,
    episodes: list[Episode],
    config: TwinConfig,
    every_h: int = 6,
    horizon_h: int = 24,
) -> dict[str, Any]:
    """On held-out states visited under usual practice: does the policy rank actions like
    their twin counterfactual effects, and what does its choice cost against the best one?

    Caveat: distilled variants are trained to match exactly this target on other states;
    a higher score shows they generalize their target, not that their decisions are better."""
    rank_corr, top1, regret, regret_none = [], [], [], []
    for episode in episodes:
        twin = DigitalTwin(episode, config)
        kinds = action_types(twin)
        state: TwinState = twin.reset()
        start = state.t
        while state.t < min(episode.decision_end, episode.hours - horizon_h):
            mask = twin.mask(state)
            if (state.t - start) % every_h == 0 and mask.sum() > 2:
                q = counterfactual_returns(twin, state, horizon_h)
                logits = policy.logits(features(twin, state), kinds)
                feasible = np.flatnonzero(mask)
                value = spearman(logits[feasible], q[feasible])
                if value is not None:
                    rank_corr.append(value)
                choice = int(feasible[np.argmax(logits[feasible])])
                best = float(np.nanmax(q))
                top1.append(float(q[choice] >= best - 1e-9))
                regret.append(best - float(q[choice]))
                regret_none.append(best - float(q[0]))
            twin.step(state, 0)
    return {
        "states": len(top1),
        "spearman_logits_vs_counterfactual": float(np.mean(rank_corr)) if rank_corr else None,
        "top1_agreement": float(np.mean(top1)) if top1 else None,
        "mean_regret_policy": float(np.mean(regret)) if regret else None,
        "mean_regret_no_action": float(np.mean(regret_none)) if regret_none else None,
        "horizon_h": horizon_h,
    }


def oracle(horizon_h: int = 24) -> PolicyFactory:
    """One-step counterfactual lookahead with the twin at every hour, usual practice after.
    A strong reference, not an upper bound: it is myopic and ignores its own future actions."""

    def factory(twin: DigitalTwin) -> Policy:
        def act(state: TwinState) -> int:
            if twin.mask(state).sum() == 1:
                return 0
            return int(np.nanargmax(counterfactual_returns(twin, state, horizon_h)))

        return act

    return factory


def sanitize(value: Any) -> Any:
    """Replace NaN and infinities by None so that the report is strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [sanitize(v) for v in value]
    return value
