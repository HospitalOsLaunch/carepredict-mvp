"""Augmented data and experiments that stay anchored to the history.

- `anchoring_report`: does the augmented environment stay on the support of the real data?
  Coverage of the real 1st-99th percentile range, ratios of means and standard deviations,
  lag-1 autocorrelation, for every endogenous variable and action.
- `virtual_experiments`: randomized experiments run in the twin on (synthetic) units. The
  verifiable answer is the difference in means of the table shown; the twin's true
  sample-average effect and the Welch standard error come as metadata. Experiments the
  data owner never ran, as many as needed, on the same causal structure.
- `transitions`: counterfactually complete offline-RL data: for each state, every action
  with its reward and next observation under common random numbers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .env import TwinEnv, _num
from .export import (
    STATUS,
    _contrast,
    _one_step,
    _prob,
    _sample,
    path_identification,
)


# -- anchoring ----------------------------------------------------------------------------------
def _lag1(x: NDArray[np.float64], length: int) -> float | None:
    """Mean lag-1 autocorrelation over windows of `length` periods of the rows of x
    (entities x periods). Same window length for real and synthetic series: the estimator
    is biased downward on short windows."""
    out = []
    for row in x:
        for start in range(0, len(row) - length + 1, length):
            w = row[start : start + length]
            w = w[~np.isnan(w)]
            if len(w) > 3 and np.std(w[:-1]) > 0 and np.std(w[1:]) > 0:
                out.append(float(np.corrcoef(w[:-1], w[1:])[0, 1]))
    return float(np.mean(out)) if out else None


def anchoring_report(env: TwinEnv, episodes: int = 32, seed: int = 0) -> dict[str, Any]:
    """Augmented episodes under the observed behaviour, compared with the real panel."""
    names = [*env.causal_actions, *env.twin.order]
    synth: dict[str, list[NDArray[np.float64]]] = {n: [] for n in names}
    rng = np.random.default_rng(seed)
    for _ in range(episodes):
        state = env.reset(int(rng.integers(2**31)))
        start = state.t
        while not env.done(state):
            env.step(state, env.behaviour_action(state))
        for n in names:
            synth[n].append(state.values[n][0, start : state.stop].copy())
    report: dict[str, Any] = {"episodes": episodes, **env.info(), "variables": {}}
    warnings: list[str] = []
    for n in names:
        real = env.panel.values[n]
        r = real[~np.isnan(real)]
        s = np.concatenate(synth[n]) if synth[n] else np.zeros(0)
        s = s[~np.isnan(s)]
        if len(r) < 2 or len(s) < 2:
            continue
        lo, hi = np.quantile(r, [0.01, 0.99])
        coverage = float(np.mean((s >= lo) & (s <= hi)))
        sd_r, sd_s = float(np.std(r)), float(np.std(s))
        entry: dict[str, Any] = {
            "real_mean": float(np.mean(r)),
            "synthetic_mean": float(np.mean(s)),
            "real_sd": sd_r,
            "synthetic_sd": sd_s,
            "sd_ratio": sd_s / sd_r if sd_r > 0 else None,
            "coverage_p1_p99": coverage,
        }
        if env.panel.T > 3 and env.horizon > 3:
            entry["window"] = env.horizon
            entry["real_lag1"] = _lag1(real, env.horizon)
            entry["synthetic_lag1"] = _lag1(np.vstack(synth[n]), env.horizon)
        report["variables"][n] = entry
        ratio = entry["sd_ratio"]
        if n in env.twin.order and env.scenario is None:
            if coverage < 0.9:
                warnings.append(f"{n}: {coverage:.0%} of synthetic values in the real p1-p99")
            if ratio is not None and not 0.5 <= ratio <= 2.0:
                warnings.append(f"{n}: synthetic/real standard deviation ratio {ratio:.2f}")
    report["warnings"] = warnings
    report["passes"] = not warnings
    return report


# -- virtual experiments --------------------------------------------------------------------------
def _experiment_table(rows: list[dict[str, Any]], columns: list[str]) -> str:
    head = "| " + " | ".join(["unit", *columns]) + " |"
    lines = [head, "|" + "---|" * (len(columns) + 1)]
    for i, r in enumerate(rows):
        cells = [r[c] if isinstance(r[c], str) else f"{r[c]:.4g}" for c in columns]
        lines.append("| " + " | ".join([str(i + 1), *cells]) + " |")
    return "\n".join(lines)


def virtual_experiments(
    env: TwinEnv,
    tables: int,
    units: int,
    rng: np.random.Generator,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Randomized experiments in the twin, one table per record, for every identified
    (action, outcome) pair of the same period."""
    env = env.plain()  # one-step questions: no lead times or events
    twin, spec = env.twin, env.spec
    covariates = [*env.pre, *spec.names("exogenous", "covariate")]
    out: list[dict[str, Any]] = []
    for action in env.actions:
        low, high = _contrast(env, action)
        for outcome in twin.order:
            label, path = path_identification(twin, action, outcome)
            if label in ("none", "unidentified"):
                continue
            binary = twin.equations[outcome].kind == "logistic"
            for k in range(tables):
                sample = _sample(env, units, rng)
                arms = rng.permutation(np.arange(len(sample)) % 2)  # balanced randomization
                shown: list[dict[str, Any]] = []
                y_obs, effects = [], []
                for row, arm in zip(sample, arms, strict=True):
                    level = high if arm else low
                    y = _one_step(env, row, {action: level}, outcome)
                    if binary:
                        p1 = _prob(env, row, {action: high}, outcome)
                        p0 = _prob(env, row, {action: low}, outcome)
                        effects.append(p1 - p0)
                    else:
                        y1 = _one_step(env, row, {action: high}, outcome)
                        y0 = _one_step(env, row, {action: low}, outcome)
                        effects.append(y1 - y0)
                    y_obs.append(y)
                    cells: dict[str, Any] = {}
                    for c in covariates:
                        v = row.values.get(c, float("nan"))
                        levels = env.panel.categories.get(c)
                        cells[c] = levels[int(v)] if levels and not np.isnan(v) else v
                    cells[action] = level
                    cells[outcome] = y
                    shown.append(cells)
                y_arr, a_arr = np.array(y_obs), np.array(arms)
                yt, yc = y_arr[a_arr == 1], y_arr[a_arr == 0]
                diff = float(yt.mean() - yc.mean())
                se = float(np.sqrt(yt.var(ddof=1) / len(yt) + yc.var(ddof=1) / len(yc)))
                table = _experiment_table(shown, [*covariates, action, outcome])
                question = (
                    f"Units were randomly assigned to {action} = {_num(high)} or "
                    f"{action} = {_num(low)} (half each). From the table, estimate the average "
                    f"effect on {outcome} of {action} = {_num(high)} versus {_num(low)} by the "
                    "difference in means."
                )
                out.append(
                    {
                        "id": f"{env.name}-vx-{action}-{outcome}-{k}",
                        "type": "virtual_experiment",
                        "rung": 2,
                        "question": question,
                        "context": f"Randomized experiment ({len(shown)} units):\n{table}",
                        "answer": diff,
                        "tolerance": max(1e-3 * abs(diff), 1e-6),
                        "context_answer": diff,
                        "context_identifiable": True,
                        "welch_se": se,
                        "twin_sample_effect": float(np.mean(effects)),
                        "n_treated": int(len(yt)),
                        "n_control": int(len(yc)),
                        "action": action,
                        "outcome": outcome,
                        "identification": {
                            "label": label,
                            "path": path,
                            "default_graph": spec.default_graph,
                        },
                        "status": STATUS,
                        **(dict(meta) if meta else {}),
                    }
                )
    return out


# -- offline RL transitions -----------------------------------------------------------------------
def transitions(
    env: TwinEnv,
    n_states: int,
    rng: np.random.Generator,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Every action from each sampled state, under common random numbers."""
    out: list[dict[str, Any]] = []
    for i, row in enumerate(_sample(env, n_states, rng)):
        state = row.state
        observation = env.observe(state)
        behaviour = env.action_label(row.action)
        for a in env.legal_actions(state):
            branch = env.clone(state)
            reward = env.step(branch, a)
            done = env.done(branch)
            out.append(
                {
                    "id": f"{env.name}-tr-{i}-{a}",
                    "state_id": f"{env.name}-st-{i}",
                    "observation": observation,
                    "action": env.action_label(a),
                    "action_index": a,
                    "reward": reward,
                    "next_observation": None if done else env.observe(branch),
                    "done": done,
                    "behaviour_action": behaviour,
                    "status": STATUS,
                    **(dict(meta) if meta else {}),
                }
            )
    return out
