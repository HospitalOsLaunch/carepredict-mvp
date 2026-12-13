"""Offline evaluation: twin fidelity on held-out real weeks, paired policy comparison and
alignment of the trained policy with twin counterfactual effects."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .calibrate import RecordSet, observed_occupancy
from .contract import PROVENANCES
from .env import DigitalTwin, Policy, TwinConfig, counterfactual_returns, usual_practice
from .policy import SoftmaxPolicy, action_types, features

PolicyFactory = Callable[[DigitalTwin], Policy]
METRICS = ("ed_wait_h", "outliers", "cancellations", "surge_bed_h", "aval_bed_h", "expedites")
PROGRAMME = PROVENANCES.index("programme")


def census_trace(twin: DigitalTwin, policy: Policy = usual_practice) -> NDArray[np.int64]:
    """Hourly census per unit over the whole episode (unit x hour), warm-up included."""
    state = twin.initial_state()
    trace = np.zeros((twin.U, twin.episode.hours), dtype=np.int64)
    while not twin.done(state):
        twin.step(state, policy(state))
        trace[:, state.t - 1] = [len(unit) for unit in state.units]
    return trace


def fidelity(window: RecordSet, episode: Episode, config: TwinConfig) -> dict[str, Any]:
    """Usual-practice replay versus the census implied by the observed stays.

    The twin receives the observed exogenous terms; the gap measures how well its placement
    and exit mechanics reproduce what happened (after warm-up)."""
    simulated = census_trace(DigitalTwin(episode, config))[:, episode.warmup_h :]
    observed = observed_occupancy(window)[:, episode.warmup_h : episode.hours]
    error = np.abs(simulated - observed)
    lo = episode.warmup_h
    waits = [
        r.observed_admission_h - r.arrival_h
        for r in window.records
        if r.provenance != PROGRAMME and r.arrival_h >= lo
    ]
    twin = DigitalTwin(episode, config)
    state = twin.reset()
    twin.rollout(state, usual_practice)
    urgent = sum(1 for h in episode.arrivals[lo:] for a in h if a.provenance != PROGRAMME)
    return {
        "census_mae_per_unit_hour": float(error.mean()),
        "census_relative_mae": float(error.sum() / max(observed.sum(), 1)),
        "census_bias": float((simulated - observed).mean()),
        "observed_mean_bed_wait_h": float(np.mean(waits)) if waits else None,
        "twin_mean_bed_wait_h": float(state.totals["ed_wait_h"] / max(urgent, 1)),
    }


def _bootstrap(values: NDArray[np.float64], rng: np.random.Generator) -> tuple[float, float]:
    if len(values) < 2:
        return float("nan"), float("nan")
    draws = rng.integers(0, len(values), size=(2000, len(values)))
    means = values[draws].mean(axis=1)
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


def paired_evaluation(
    episodes: list[Episode],
    policies: Mapping[str, PolicyFactory],
    config: TwinConfig,
    reference: str = "pratique_habituelle",
    seed: int = 0,
) -> dict[str, Any]:
    """Each policy on each episode with identical exogenous draws; deltas paired by episode."""
    totals: dict[str, list[dict[str, float]]] = {name: [] for name in policies}
    for episode in episodes:
        for name, factory in policies.items():
            twin = DigitalTwin(episode, config)
            state = twin.reset()
            twin.rollout(state, factory(twin))
            twin.check(state)
            totals[name].append(state.totals)
    rng = np.random.default_rng(seed)
    summary: dict[str, Any] = {"episodes": len(episodes), "reference": reference, "policies": {}}
    for name, rows in totals.items():
        entry: dict[str, Any] = {}
        for metric in (*METRICS, "reward"):
            values = np.asarray([row[metric] for row in rows])
            ref = np.asarray([row[metric] for row in totals[reference]])
            delta = values - ref
            low, high = _bootstrap(delta, rng)
            entry[metric] = {
                "mean": float(values.mean()),
                "delta_vs_reference": float(delta.mean()),
                "delta_ci95": [low, high],
            }
        summary["policies"][name] = entry
    return summary


def _spearman(x: NDArray[np.float64], y: NDArray[np.float64]) -> float:
    rx, ry = np.argsort(np.argsort(x)), np.argsort(np.argsort(y))
    if rx.std() == 0 or ry.std() == 0:
        return float("nan")
    return float(np.corrcoef(rx, ry)[0, 1])


def causal_alignment(
    policy: SoftmaxPolicy,
    episodes: list[Episode],
    config: TwinConfig,
    every_h: int = 6,
    horizon_h: int = 24,
) -> dict[str, Any]:
    """On held-out states visited under usual practice: does the policy rank actions like
    their twin counterfactual effects, and what does its choice cost against the best one?"""
    spearman, top1, regret, regret_none = [], [], [], []
    for episode in episodes:
        twin = DigitalTwin(episode, config)
        kinds = action_types(twin)
        state = twin.reset()
        start = state.t
        while not twin.done(state):
            mask = twin.mask(state)
            if (state.t - start) % every_h == 0 and mask.sum() > 2:
                q = counterfactual_returns(twin, state, horizon_h)
                logits = policy.logits(features(twin, state), kinds)
                feasible = np.flatnonzero(mask)
                spearman.append(_spearman(logits[feasible], q[feasible]))
                choice = int(feasible[np.argmax(logits[feasible])])
                best = float(np.nanmax(q))
                top1.append(float(q[choice] >= best - 1e-9))
                regret.append(best - float(q[choice]))
                regret_none.append(best - float(q[0]))
            twin.step(state, 0)
    values = np.asarray([s for s in spearman if not np.isnan(s)])
    return {
        "states": len(top1),
        "spearman_logits_vs_counterfactual": float(values.mean()) if len(values) else None,
        "top1_agreement": float(np.mean(top1)) if top1 else None,
        "mean_regret_policy": float(np.mean(regret)) if regret else None,
        "mean_regret_no_action": float(np.mean(regret_none)) if regret_none else None,
        "horizon_h": horizon_h,
    }


def oracle(horizon_h: int = 24) -> PolicyFactory:
    """One-step counterfactual lookahead with the twin at every hour (reference, costly)."""

    def factory(twin: DigitalTwin) -> Policy:
        def act(state: Any) -> int:
            if twin.mask(state).sum() == 1:
                return 0
            return int(np.nanargmax(counterfactual_returns(twin, state, horizon_h)))

        return act

    return factory
