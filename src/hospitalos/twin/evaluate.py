"""Offline evaluation: twin fidelity on held-out real weeks, paired policy comparison,
robustness to misspecified twin hypotheses, alignment with twin counterfactuals, the rollout
oracle, and the statistics pooled over clusters (Student interval, Holm correction)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .calibrate import RecordSet, observed_occupancy
from .contract import PROVENANCES
from .env import (
    TOTALS,
    DigitalTwin,
    Patient,
    Policy,
    TwinConfig,
    TwinState,
    counterfactual_returns,
    usual_practice,
)
from .policy import SoftmaxPolicy, action_types, features

PolicyFactory = Callable[[DigitalTwin], Policy]
# per-episode metrics of a paired block; downstream-request counters only where the twin has them
METRICS = tuple(
    metric
    for metric in (
        "ed_wait_h",
        "outliers",
        "cancellations",
        "surge_bed_h",
        "aval_bed_h",
        "expedites",
        "requests",
        "requests_effective",
    )
    if metric in TOTALS
)
PROGRAMME = PROVENANCES.index("programme")
# two-sided 97.5 % Student quantiles, df = 1..30
T975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip
# Alternative twin hypotheses: a policy trained under the base twin is re-evaluated under
# each one without retraining (does its benefit survive a wrong action-effect model?).
# An entry applies only if every key is a `TwinConfig` field (see `applicable_overrides`).
MISSPECIFICATIONS: dict[str, dict[str, Any]] = {
    "hebergement_couteux": {"outlier_los_factor": 1.4},
    "aval_peu_efficace": {"expedite_success": 0.3, "expedite_hours": 12},
    "aval_tres_efficace": {"expedite_success": 0.9, "expedite_hours": 36},
    "lits_supp_moins_chers": {"w_surge_h": 0.1},
    # preregistration S5 (bench v2 hypotheses)
    "orientation_peu_fiable": {"orientation_accuracy": 0.6},
    "offre_conservee": {"offer_held": True},
}


def applicable_overrides(
    entries: Mapping[str, Mapping[str, Any]], target: type[Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """Split override entries into those whose keys are all fields of the dataclass `target`
    and the others, reported with their unknown keys instead of failing or being dropped."""
    known = {f.name for f in fields(target)}
    applied: dict[str, dict[str, Any]] = {}
    skipped: dict[str, list[str]] = {}
    for name, overrides in entries.items():
        unknown = sorted(set(overrides) - known)
        if unknown:
            skipped[name] = unknown
        else:
            applied[name] = dict(overrides)
    return applied, skipped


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


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta function (modified Lentz)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        for numerator in (
            m * (b - m) * x / ((qam + m2) * (a + m2)),
            -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2)),
        ):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < 1e-15:
            break
    return h


def regularized_beta(a: float, b: float, x: float) -> float:
    """I_x(a, b), the regularized incomplete beta function."""
    if not 0.0 <= x <= 1.0:
        raise ValueError("x must lie in [0, 1]")
    if x in (0.0, 1.0):
        return x
    log_front = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )  # fmt: skip
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(log_front) * _betacf(a, b, x) / a
    return 1.0 - math.exp(log_front) * _betacf(b, a, 1.0 - x) / b


def student_p_value(t: float, df: int) -> float:
    """Two-sided p-value of a Student statistic: P(|T_df| >= |t|) = I_{df/(df+t^2)}(df/2, 1/2)."""
    if df < 1:
        raise ValueError("at least one degree of freedom")
    return regularized_beta(df / 2.0, 0.5, df / (df + t * t))


def cluster_test(values: list[float] | NDArray[np.float64]) -> dict[str, Any]:
    """Mean over clusters, 95 % Student interval (n - 1 degrees of freedom) and two-sided
    p-value of a zero mean. The cluster mean is the statistical unit; with fewer than two
    clusters, or no spread, the interval or the p-value is undefined (None)."""
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    low, high = t_interval(x)
    sd = float(x.std(ddof=1)) if n >= 2 else None
    p_value = None
    if sd is not None and sd > 0:
        p_value = student_p_value(float(x.mean()) / (sd / math.sqrt(n)), n - 1)
    return {
        "clusters": n,
        "mean": float(x.mean()) if n else None,
        "sd": sd,
        "ci95": [low, high],
        "p_value": p_value,
        "values": x.tolist(),
    }


def holm(p_values: Mapping[str, float | None], alpha: float = 0.05) -> dict[str, dict[str, Any]]:
    """Holm step-down correction over a family of hypotheses (family-wise error alpha).

    Adjusted p of the i-th smallest p (1-based): max over j <= i of min(1, (m - j + 1) p_j);
    a hypothesis is rejected when its adjusted p is <= alpha. A missing p-value (undefined
    test) counts in the family as p = 1, so it can never make another test easier to pass.
    Ties are ordered by name, which does not change the adjusted values."""
    m = len(p_values)
    ordered = sorted(
        p_values.items(), key=lambda item: (1.0 if item[1] is None else item[1], item[0])
    )
    out: dict[str, dict[str, Any]] = {}
    running = 0.0
    for rank, (name, p) in enumerate(ordered):
        running = max(running, min(1.0, (m - rank) * (1.0 if p is None else p)))
        out[name] = {"p_value": p, "p_holm": running, "reject": running <= alpha}
    return out


def paired_evaluation(
    episodes: list[Episode],
    policies: Mapping[str, PolicyFactory],
    config: TwinConfig,
    reference: str = "pratique_habituelle",
    baseline: str | None = None,
) -> dict[str, Any]:
    """Each policy on each episode with identical exogenous draws; deltas paired by episode.
    Policies act until the episode's decision end, usual practice runs the tail.

    `baseline` names a second comparator (the best tuned rule): a learned policy is only
    worth its complexity if its paired delta against that rule excludes zero. Every metric
    keeps its per-episode values (episode order of `episode_labels`), so that any pooled or
    paired analysis can be recomputed exactly from the report."""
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
        "episode_labels": [episode.label for episode in episodes],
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
                "per_episode": values.tolist(),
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
    alternatives: Mapping[str, Mapping[str, Any]] = MISSPECIFICATIONS,
    baseline: str | None = None,
) -> dict[str, Any]:
    """Paired evaluation of fixed policies under each alternative twin hypothesis. Entries
    must be applicable to `TwinConfig` (filter them first with `applicable_overrides`)."""
    applied, skipped = applicable_overrides(alternatives, TwinConfig)
    if skipped:
        raise ValueError(f"overrides with unknown TwinConfig fields: {skipped}")
    return {
        name: {
            "overrides": overrides,
            **paired_evaluation(
                episodes, policies, replace(config, **overrides), baseline=baseline
            ),
        }
        for name, overrides in applied.items()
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
    continuation: PolicyFactory | None = None,
) -> dict[str, Any]:
    """On held-out states visited under usual practice: does the policy rank actions like
    their twin counterfactual effects (each action followed by `continuation`, usual practice
    by default), and what does its choice cost against the best one?

    Caveat: distilled variants are trained to match exactly this target on other states;
    a higher score shows they generalize their target, not that their decisions are better."""
    rank_corr, top1, regret, regret_none = [], [], [], []
    for episode in episodes:
        twin = DigitalTwin(episode, config)
        follow = usual_practice if continuation is None else continuation(twin)
        kinds = action_types(twin)
        state: TwinState = twin.reset()
        start = state.t
        while state.t < min(episode.decision_end, episode.hours - horizon_h):
            mask = twin.mask(state)
            if (state.t - start) % every_h == 0 and mask.sum() > 2:
                q = counterfactual_returns(twin, state, horizon_h, follow)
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


class _RequestLog(DigitalTwin):
    """Twin that records, for every early downstream request that shortened a stay, the
    request hour, the new exit and the exit under usual practice (diagnostic only)."""

    def __init__(self, episode: Episode, config: TwinConfig) -> None:
        super().__init__(episode, config)
        self.effective: list[tuple[int, int, int]] = []

    def _clear(self, state: TwinState, patient: Patient, t: int) -> None:
        requested, before = patient.requested_h, patient.aval_left
        super()._clear(state, patient, t)
        if requested is not None and patient.need_aval and patient.aval_left < before:
            self.effective.append((requested, t + patient.aval_left, t + before))


def request_timing(
    episodes: list[Episode], factory: PolicyFactory, config: TwinConfig, horizon_h: int
) -> dict[str, Any]:
    """How much of the effect of `demander_aval` the evaluation and a `horizon_h` branch can
    see (review R1, M1): the bed-hours freed by effective early requests (between the new
    exit and the usual exit) that fall within `horizon_h` hours of the request and within
    the evaluated episode, and the true-need requests still pending at the episode end,
    whose cost is counted and whose benefit never is."""
    requests = pending = 0
    freed = in_episode = in_horizon = 0.0
    lead: list[int] = []
    for episode in episodes:
        twin = _RequestLog(episode, config)
        state = twin.reset()
        twin.rollout(state, factory(twin))
        requests += int(state.totals["requests"])
        pending += sum(
            1
            for unit in state.units
            for p in unit
            if p.requested_h is not None and p.need_aval and p.cleared_h is None
        )
        for requested, new_exit, usual_exit in twin.effective:
            freed += usual_exit - new_exit
            in_episode += max(0, min(usual_exit, episode.hours) - new_exit)
            in_horizon += max(0, min(usual_exit, requested + horizon_h) - new_exit)
            lead.append(new_exit - requested)
    return {
        "horizon_h": horizon_h,
        "episodes": len(episodes),
        "requests": requests,
        "effective_requests": len(lead),
        "pending_true_need_at_end": pending,
        "freed_bed_h": freed,
        "share_freed_within_episode": in_episode / freed if freed else None,
        "share_freed_within_horizon": in_horizon / freed if freed else None,
        "share_new_exit_beyond_horizon": float(np.mean(np.asarray(lead) > horizon_h))
        if lead
        else None,
        "median_request_to_new_exit_h": float(np.median(lead)) if lead else None,
    }


def oracle(horizon_h: int = 24, base: PolicyFactory | None = None) -> PolicyFactory:
    """Rollout policy (Bertsekas): at every hour, a one-step lookahead over all feasible
    actions with the twin, each followed by the `base` policy (usual practice by default)
    for the rest of `horizon_h` hours; the best action is played (first one on ties).

    Clairvoyant (review R1, minor 7): on a replayed test week the branches run on the
    realized future of that week (arrivals, durations, exogenous draws), which no deployable
    policy knows; a planner would have to simulate sampled futures instead. A reference for
    what perfect lookahead over `horizon_h` hours gives, not an attainable policy.

    Not an upper bound. Because the twin is deterministic given its exogenous draws and the
    base policies are functions of the state, the rollout is at least as good as `base` when
    the horizon reaches the episode end (cost improvement); with a truncated horizon it is
    a strong reference without that guarantee."""

    def factory(twin: DigitalTwin) -> Policy:
        follow = usual_practice if base is None else base(twin)

        def act(state: TwinState) -> int:
            if twin.mask(state).sum() == 1:
                return 0
            return int(np.nanargmax(counterfactual_returns(twin, state, horizon_h, follow)))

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
