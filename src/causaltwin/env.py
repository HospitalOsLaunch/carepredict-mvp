"""Training environment over a fitted twin: one entity, a window of periods, an agent that
sets the actions.

Modes:

- `replay`: an entity's real (pseudonymized) history, with its abducted exogenous terms.
  Every branch is a counterfactual of what actually happened.
- `augmented`: new futures. The exogenous terms are resampled, either as blocks of real
  residuals (`bootstrap`) or as Gaussian draws with the fitted residual covariance
  (`gaussian`, which reuses no row-level value). The exogenous drivers come from another
  entity and window, and each episode samples the coefficients of the edges identified only
  by a prior within their declared range.

Augmentation keeps a historical anchor:

- `anchor` (alpha in [0, 1]) mixes the abducted exogenous terms of the entity's own window
  with fresh ones (sqrt(alpha) * history + sqrt(1 - alpha) * fresh for linear equations, the
  historical uniform with probability alpha for binary ones), and keeps the entity's own
  drivers with probability alpha. alpha = 0: new futures; alpha = 1: the real history, with
  simulated decisions.
- a `Scenario` shifts or rescales exogenous drivers, scales the volatility of the fresh
  terms and stresses effects, on top of the fitted twin;
- `epistemic` draws the coefficients of the action edges from N(estimate, se) at each
  episode (estimation uncertainty), in addition to the declared prior ranges.
- `driver_jitter` (a fraction of the standard deviation) smooths the resampled continuous
  drivers and covariates (smoothed bootstrap, scaled by sqrt(1 - alpha)): a synthetic
  context never copies the attribute vector of a real entity.

The reward is the spec objective at each period, minus the action costs.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from .panel import Panel
from .scm import CausalTwin, EffectKey, Values
from .spec import Scenario

MAX_ACTIONS = 64
TEXT = {
    "en": {
        "domain": "Domain",
        "entity": "Entity",
        "period": "Period",
        "state": "Observed state",
        "previous": "previous period",
        "drivers": "External drivers (current period)",
        "actions": "Possible actions (answer with the JSON object of one line)",
        "keep": "default, change nothing",
        "objective": "Objective: maximize",
        "cost": "cost",
    },
    "fr": {
        "domain": "Domaine",
        "entity": "Entité",
        "period": "Période",
        "state": "État observé",
        "previous": "période précédente",
        "drivers": "Facteurs externes (période en cours)",
        "actions": "Actions possibles (répondre par l'objet JSON d'une ligne)",
        "keep": "par défaut, ne rien changer",
        "objective": "Objectif : maximiser",
        "cost": "coût",
    },
}


@dataclass
class EnvState:
    entity: str
    origin: int  # panel period index of the window start
    t: int  # current index within the window
    stop: int
    values: Values  # name -> (1, window)
    noise: Values
    rng: np.random.Generator
    policy_rng: np.random.Generator  # behaviour draws, separate so branches stay aligned
    effects: dict[EffectKey, float] = field(default_factory=dict)
    total: float = 0.0
    seed: int = 0  # episode seed (forecast branches draw from it, never the realized noise)

    def clone(self) -> Self:
        """An independent branch. Subclasses extend it: a shallow copy keeps the class and
        every immutable field, then each level copies its own mutable containers."""
        out = copy.copy(self)
        out.values = {k: v.copy() for k, v in self.values.items()}
        out.noise = {k: v.copy() for k, v in self.noise.items()}
        out.rng = copy_rng(self.rng)
        out.policy_rng = copy_rng(self.policy_rng)
        out.effects = dict(self.effects)
        return out


def copy_rng(rng: np.random.Generator) -> np.random.Generator:
    """An independent generator in the same state: the same draws as `copy.deepcopy`, about
    four times faster (clones are the inner loop of every counterfactual return)."""
    bit = rng.bit_generator
    fresh = type(bit)(0)
    fresh.state = bit.state
    return np.random.Generator(fresh)


_MAX = float(np.finfo(np.float64).max)


def finite(x: float) -> float:
    """`float(np.nan_to_num(x))` for one number, without the array machinery."""
    v = float(x)
    if v != v:
        return 0.0
    if v == math.inf:
        return _MAX
    if v == -math.inf:
        return -_MAX
    return v


def _normal_factor(cov: NDArray[np.float64]) -> NDArray[np.float64] | None:
    """Factor of `cov` for correlated normal draws, computed once instead of one SVD per draw
    (as `Generator.multivariate_normal(method="svd")` does). Checked at once against NumPy:
    on any difference, draws go back to NumPy (None)."""
    cov = np.asarray(cov, dtype=np.double)
    u, s, vh = np.linalg.svd(cov)
    if not np.allclose(np.dot(vh.T * s, vh), cov, rtol=1e-8, atol=1e-8):
        warnings.warn(
            "covariance is not symmetric positive-semidefinite.", RuntimeWarning, stacklevel=3
        )
    factor: NDArray[np.float64] = u * np.sqrt(s)
    k = cov.shape[0]
    for size in (1, 7):
        ours, ref = np.random.default_rng(size), np.random.default_rng(size)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            expected = ref.multivariate_normal(np.zeros(k), cov, size=size)
        if not np.array_equal(_correlated_normals(ours, cov, factor, size), expected):
            return None
    return factor


def _correlated_normals(
    rng: np.random.Generator,
    cov: NDArray[np.float64],
    factor: NDArray[np.float64] | None,
    size: int,
) -> NDArray[np.float64]:
    """`rng.multivariate_normal(0, cov, size)`, the same draws, with a precomputed factor."""
    k = cov.shape[0]
    if factor is None:
        out: NDArray[np.float64] = rng.multivariate_normal(np.zeros(k), cov, size=size)
        return out
    x = rng.standard_normal([size, k]).reshape(-1, k)
    return (np.zeros(k) + x @ factor.T).reshape(size, k)


def _fmt(x: float) -> str:
    if np.isnan(x):
        return "n/a"
    return f"{x:.4g}"


class TwinEnv:
    def __init__(
        self,
        twin: CausalTwin,
        panel: Panel,
        horizon: int = 14,
        mode: str = "replay",
        noise: str = "bootstrap",
        block: int = 7,
        effects: Mapping[EffectKey, float] | None = None,
        sample_priors: bool = True,
        burn_in: int | None = None,
        expected_binary_reward: bool = True,
        lang: str = "en",
        seed: int = 0,
        anchor: float = 0.0,
        scenario: Scenario | None = None,
        epistemic: bool = False,
        driver_jitter: float = 0.0,
    ) -> None:
        if mode not in ("replay", "augmented"):
            raise ValueError(f"unknown mode {mode!r}")
        if noise not in ("bootstrap", "gaussian"):
            raise ValueError(f"unknown noise {noise!r}")
        if not 0.0 <= anchor <= 1.0:
            raise ValueError("anchor must be in [0, 1]")
        if scenario is not None and mode == "replay":
            raise ValueError("scenarios apply to augmented episodes, not to the replay")
        self.anchor, self.scenario, self.epistemic = anchor, scenario, epistemic
        self.driver_jitter = driver_jitter
        self.scenario_name = scenario.name if scenario is not None else "historical"
        self.twin, self.panel, self.spec = twin, panel, twin.spec
        self.name = twin.spec.name
        self.horizon, self.mode, self.noise_mode, self.block = horizon, mode, noise, block
        self.fixed_effects = dict(effects or {})
        self.sample_priors = sample_priors
        self.expected_binary_reward = expected_binary_reward
        self.pre = twin.pre_decision
        self.post = tuple(t for t in twin.order if t not in self.pre)
        self.lang = lang
        self.lag = twin.max_lag
        if burn_in is None:  # augmented windows start from a simulated, not a real, state
            burn_in = 0 if mode == "replay" or not panel.T > 1 else max(7, 2 * self.lag)
        self.burn = burn_in
        if self.lag + self.burn + horizon > panel.T:
            raise ValueError(
                f"{panel.T} periods cannot hold a lag of {self.lag}, a burn-in of {self.burn} "
                f"and a horizon of {horizon}"
            )
        self._abducted = twin.abduct(panel, np.random.default_rng(seed))
        self._cov_names, self._cov = twin.residual_covariance(panel)
        self._cov_factor = _normal_factor(self._cov) if self._cov_names else None
        # causal levers are variables of the twin; operational levers (an order quantity...)
        # belong to the systems around it (systems.py) and never enter the equations
        self.causal_actions = self.spec.names("action")
        self._causal = set(self.causal_actions)
        operational = self._operational_levers()
        self.operational_defaults = {k: d for k, (_, d) in operational.items()}
        self.actions = (*self.causal_actions, *operational)
        self.levels = {a: self._levels(a) for a in self.causal_actions}
        self.levels.update({k: levels for k, (levels, _) in operational.items()})
        self.action_table = self._grid(self.actions)
        self.world_table = self._grid(self.causal_actions)
        self.scenario_effects = self._scenario_effects()
        # the reward, compiled once: objective terms and the cost of each causal lever
        self._terms = tuple((t.weight, t.variables) for t in self.spec.objective.terms)
        self._lever_costs: dict[str, tuple[float, float]] = {}
        for a in self.causal_actions:
            cost = self.spec.variable(a).cost
            if cost:
                self._lever_costs[a] = (cost, self.twin.default_level(a))
        self._jitter_sd = {
            v.name: float(np.nanstd(panel.values[v.name]))
            for v in self.spec.by_role("exogenous", "covariate")
            if v.type == "continuous" and v.name in panel.values
        }
        # names an observer sees (None: all); agent views restrict it (multiagent.py)
        self.visible: frozenset[str] | None = None

    def shows(self, name: str) -> bool:
        """Whether this view shows the variable, lever or system `name`."""
        return self.visible is None or name in self.visible

    def _scenario_effects(self) -> dict[EffectKey, float]:
        out: dict[EffectKey, float] = {}
        for x in self.scenario.effects if self.scenario is not None else ():
            eq = self.twin.equations.get(x.target)
            if eq is None:
                raise ValueError(f"scenario {self.scenario_name}: {x.target!r} has no equation")
            try:
                j = eq.index(x.source, x.lag)
            except KeyError as exc:
                raise ValueError(f"scenario {self.scenario_name}: {exc}") from exc
            out[(x.target, x.source, x.lag)] = (
                x.value if x.value is not None else x.scale * float(eq.coef[j])
            )
        return out

    def info(self) -> dict[str, Any]:
        """How the episodes are generated (exported with every record)."""
        return {
            "mode": self.mode,
            "noise": self.noise_mode,
            "scenario": self.scenario_name,
            "anchor": self.anchor,
            "epistemic": self.epistemic,
            "driver_jitter": self.driver_jitter,
            "horizon": self.horizon,
        }

    # -- actions ---------------------------------------------------------------------------
    def _levels(self, action: str) -> tuple[float, ...]:
        var = self.spec.variable(action)
        if var.levels:
            return tuple(sorted(var.levels))
        if var.type == "binary":
            return (0.0, 1.0)
        x = self.panel.values[action]
        x = x[~np.isnan(x)]
        qs = np.unique(np.round(np.quantile(x, [0.1, 0.3, 0.5, 0.7, 0.9]), 6))
        return tuple(float(q) for q in qs)

    def _grid(self, names: Sequence[str]) -> list[dict[str, float]]:
        grid = list(itertools.product(*(self.levels[a] for a in names)))
        if len(grid) > MAX_ACTIONS:
            raise ValueError(f"{len(grid)} action combinations: declare fewer action levels")
        default = tuple(self._snap(a, self._default_level(a)) for a in names)
        grid.sort(key=lambda combo: combo != default)  # index 0 = change nothing
        return [dict(zip(names, combo, strict=True)) for combo in grid]

    def _operational_levers(self) -> dict[str, tuple[tuple[float, ...], float]]:
        """Levers outside the twin: name -> (levels, default). None here."""
        return {}

    def _default_level(self, action: str) -> float:
        if action in self.operational_defaults:
            return self.operational_defaults[action]
        return self.twin.default_level(action)

    def lever_description(self, action: str) -> str:
        """Description of a lever for tool schemas."""
        var = self.spec.variable(action)
        return (var.description or action) + (f" ({var.unit})" if var.unit else "")

    def terminal_value(self, state: EnvState) -> float:
        """Value left at the end of a truncated window (none in a plain twin)."""
        return 0.0

    def objective_text(self, lang: str | None = None) -> str:
        """The reward in one sentence, for instructions."""
        terms = " + ".join(
            f"{t.weight:g}·{'×'.join(t.variables)}" for t in self.spec.objective.terms
        )
        if (lang or self.lang) == "fr":
            return f"Objectif par période : {terms}, moins le coût des leviers."
        return f"Objective per period: {terms}, minus lever costs."

    def _snap(self, action: str, value: float) -> float:
        levels = self.levels[action]
        cache: dict[str, tuple[tuple[float, ...], dict[float, float]]]
        cache = self.__dict__.setdefault("_snap_cache", {})
        known = cache.get(action)
        if known is None or known[0] is not levels:  # views (plain()) bring their own levels
            known = (levels, {v: v for v in levels})
            cache[action] = known
        exact = known[1].get(value)
        if exact is not None:
            return exact
        grid = np.asarray(levels)
        return float(grid[int(np.argmin(np.abs(grid - value)))])

    def _table_index(self) -> dict[tuple[float, ...], int]:
        """Combination -> first index in the action table, rebuilt when the table changes."""
        known = self.__dict__.get("_index_cache")
        if known is None or known[0] is not self.action_table or known[1] != self.actions:
            index: dict[tuple[float, ...], int] = {}
            for i, combo in enumerate(self.action_table):
                index.setdefault(tuple(combo[a] for a in self.actions), i)
            known = (self.action_table, self.actions, index)
            self._index_cache = known
        table: dict[tuple[float, ...], int] = known[2]
        return table

    def action_index(
        self, levels: Mapping[str, float], base: Mapping[str, float] | None = None
    ) -> int:
        """Index of a combination of levels; a lever left out takes its level in `base`,
        or its default level."""
        fill = base or {}
        key = tuple(
            self._snap(a, float(levels.get(a, fill.get(a, self._default_level(a)))))
            for a in self.actions
        )
        found = self._table_index().get(key)
        if found is None:
            raise ValueError(f"no action matches {dict(zip(self.actions, key, strict=True))}")
        return found

    def legal_actions(self, state: EnvState) -> list[int]:
        return list(range(len(self.action_table)))

    def action_label(self, action: int) -> str:
        return json.dumps({a: _num(v) for a, v in self.action_table[action].items()})

    def default_action(self, state: EnvState) -> int:
        return 0

    def behaviour_action(self, state: EnvState) -> int:
        """The logged action (replay mode) or a draw from the observed behaviour
        (augmented mode), snapped to the grid."""
        if self.mode == "replay":
            logged = {a: float(state.values[a][0, state.t]) for a in self.causal_actions}
        else:
            drawn = self.twin.sample_actions(state.values, state.t, state.policy_rng)
            logged = {a: float(v[0]) for a, v in drawn.items()}
        logged = {a: v for a, v in logged.items() if not np.isnan(v)}
        return self.action_index(logged)

    def variant(self, effects: Mapping[EffectKey, float]) -> TwinEnv:
        """Same environment with some coefficients overridden (states stay compatible)."""
        other = copy.copy(self)
        other.fixed_effects = {**self.fixed_effects, **effects}
        return other

    def keep_levels(self, state: EnvState | None) -> dict[str, float] | None:
        """Levels of "change nothing" at `state` (None without a state)."""
        return None if state is None else dict(self.action_table[self.default_action(state)])

    def parse_action(self, text: str, state: EnvState | None = None) -> int:
        """Action index from an agent's answer: a JSON object of levels, or an index. With
        a state, a lever left out keeps its current level (otherwise its default)."""
        match = re.search(r"\{[^{}]*\}", text)
        if match:
            data = json.loads(match.group(0))
            unknown = set(data) - set(self.actions)
            if unknown:
                raise ValueError(f"unknown actions {sorted(unknown)}")
            levels = {k: float(v) for k, v in data.items()}
            return self.action_index(levels, self.keep_levels(state))
        number = re.search(r"-?\d+", text)
        if number and 0 <= int(number.group(0)) < len(self.action_table):
            return int(number.group(0))
        raise ValueError(f"cannot read an action from {text!r}")

    # -- episodes --------------------------------------------------------------------------
    def sample_effects(
        self, rng: np.random.Generator, epistemic: bool | None = None
    ) -> dict[EffectKey, float]:
        """Coefficients for one episode or variant: uniform within the declared prior ranges
        and, if `epistemic`, N(estimate, se) for the other edges leaving an action."""
        out: dict[EffectKey, float] = {}
        draw_all = self.epistemic if epistemic is None else epistemic
        actions = set(self.actions)
        for target, eq in self.twin.equations.items():
            for j, (lo, hi) in eq.priors.items():
                f = eq.features[j]
                out[(target, f.source, f.lag)] = float(rng.uniform(lo, hi))
            if not draw_all:
                continue
            for j, f in enumerate(eq.features):
                se = float(eq.se[j])
                if j in eq.priors or f.level >= 0 or f.source not in actions:
                    continue
                if np.isfinite(se) and se > 0:
                    out[(target, f.source, f.lag)] = float(rng.normal(eq.coef[j], se))
        return out

    def reset(self, seed: int, entity: int | None = None, start: int | None = None) -> EnvState:
        rng = np.random.default_rng(seed)
        policy_rng = np.random.default_rng([seed, 1])
        E, T = self.panel.E, self.panel.T
        head = self.lag + self.burn
        L = head + self.horizon
        e = int(rng.integers(E)) if entity is None else entity
        t0 = int(rng.integers(head, T - self.horizon + 1)) if start is None else start
        origin = t0 - head
        values = {k: v[e : e + 1, origin : origin + L].copy() for k, v in self.panel.values.items()}
        if self.mode == "replay":
            noise = {k: v[e : e + 1, origin : origin + L].copy() for k, v in self._abducted.items()}
            effects = dict(self.fixed_effects)
        else:
            noise = self._sample_noise(rng, L)
            if self.anchor > 0:
                self._anchor_noise(noise, e, origin, L, rng)
            if not (self.anchor > 0 and rng.uniform() < self.anchor):
                self._resample_drivers(values, rng, L)
            if self.driver_jitter > 0:
                self._jitter(values, rng)
            if self.scenario is not None:
                for d in self.scenario.drivers:
                    values[d.variable] = values[d.variable] * d.scale + d.shift
            effects = self.sample_effects(rng) if self.sample_priors else {}
            effects.update(self.scenario_effects)
            effects.update(self.fixed_effects)
        state = EnvState(
            self.panel.entities[e], origin, self.lag, L, values, noise, rng, policy_rng, effects
        )
        state.seed = seed
        if self.mode == "augmented":
            entity_label = f"synthetic-{seed}"
            state.entity = entity_label
        self._prepare(state)
        while state.t < head:  # burn-in under the observed behaviour, no reward
            for a, v in self.twin.sample_actions(state.values, state.t, policy_rng).items():
                state.values[a][0, state.t] = v[0]
            self.twin.step(state.values, state.noise, state.t, rng, effects or None, self.post)
            state.t += 1
            self._prepare(state)
        return state

    def _prepare(self, state: EnvState) -> None:
        """Realize the pre-decision variables of the current period (observable)."""
        if state.t < state.stop and self.pre:
            effects = {**state.effects, **self.fixed_effects}
            self.twin.step(state.values, state.noise, state.t, state.rng, effects or None, self.pre)

    def _sample_noise(self, rng: np.random.Generator, length: int) -> Values:
        noise: Values = {}
        E, T = self.panel.E, self.panel.T
        if self.noise_mode == "gaussian" and self._cov_names:
            draws = _correlated_normals(rng, self._cov, self._cov_factor, length)
            for j, name in enumerate(self._cov_names):
                noise[name] = draws[None, :, j].copy()
        for target, eq in self.twin.equations.items():
            if target in noise:
                continue
            if eq.kind == "logistic":
                noise[target] = rng.uniform(size=(1, length))
                continue
            out = np.zeros((1, length))
            pos = 0
            pool = self._abducted[target]
            while pos < length:
                e, s = (
                    int(rng.integers(E)),
                    int(rng.integers(self.lag, max(T - self.block, self.lag + 1))),
                )
                chunk = pool[e, s : s + self.block]
                n = min(len(chunk), length - pos)
                out[0, pos : pos + n] = np.nan_to_num(chunk[:n])
                pos += max(n, 1)
            noise[target] = out
        scale = self.scenario.noise_scale if self.scenario is not None else 1.0
        if scale != 1.0:
            for target in noise:
                if self.twin.equations[target].kind == "linear":
                    noise[target] = noise[target] * scale
        return noise

    def _jitter(self, values: Values, rng: np.random.Generator) -> None:
        width = self.driver_jitter * np.sqrt(1.0 - self.anchor)
        for name, sd in self._jitter_sd.items():
            if not sd > 0:
                continue
            var = self.spec.variable(name)
            shape = values[name].shape if var.role == "exogenous" else (1, 1)
            x = values[name] + rng.normal(0.0, width * sd, size=shape)
            if var.bounds is not None:
                x = np.clip(x, var.bounds[0], var.bounds[1])
            values[name] = x

    def _anchor_noise(
        self, noise: Values, e: int, origin: int, length: int, rng: np.random.Generator
    ) -> None:
        """Mix fresh exogenous terms with the entity's own abducted history."""
        alpha = self.anchor
        for target, fresh in noise.items():
            hist = self._abducted[target][e : e + 1, origin : origin + length]
            if self.twin.equations[target].kind == "logistic":
                keep = (rng.uniform(size=fresh.shape) < alpha) & ~np.isnan(hist)
                noise[target] = np.where(keep, hist, fresh)
            else:
                mixed = np.sqrt(alpha) * hist + np.sqrt(1.0 - alpha) * fresh
                noise[target] = np.where(np.isnan(hist), fresh, mixed)

    def _resample_drivers(self, values: Values, rng: np.random.Generator, length: int) -> None:
        names = self.spec.names("exogenous")
        if not names:
            return
        e = int(rng.integers(self.panel.E))
        s = int(rng.integers(0, self.panel.T - length + 1))
        for n in names:
            values[n][0] = self.panel.values[n][e, s : s + length]

    def clone(self, state: EnvState) -> EnvState:
        return state.clone()

    def done(self, state: EnvState) -> bool:
        return state.t >= state.stop

    def step(self, state: EnvState, action: int) -> float:
        if self.done(state):
            raise RuntimeError("episode finished")
        t = state.t
        levels = self.action_table[action]
        for a, v in levels.items():
            if a in self._causal:
                state.values[a][0, t] = v
        effects = {**state.effects, **self.fixed_effects}
        probabilities: dict[str, NDArray[np.float64]] = {}
        self.twin.step(
            state.values, state.noise, t, state.rng, effects or None, self.post, probabilities
        )
        expected = probabilities if self.expected_binary_reward else {}
        reward = self._step_reward(state, t, levels, expected)
        state.t += 1
        state.total += reward
        self._prepare(state)
        return reward

    def _step_reward(
        self,
        state: EnvState,
        t: int,
        levels: Mapping[str, float],
        expected: Mapping[str, NDArray[np.float64]],
    ) -> float:
        """Reward of period t once the twin has realized it (systems.py adds its accounts)."""
        return self.reward(state.values, t, levels, expected)

    def reward(
        self,
        values: Values,
        t: int,
        levels: Mapping[str, float],
        expected: Mapping[str, NDArray[np.float64]] | None = None,
    ) -> float:
        """Objective at period t minus action costs. A binary variable listed in
        `expected` counts by its success probability (same expectation, less variance)."""
        return self.charge(self.objective(values, t, expected), levels)

    def objective(
        self,
        values: Values,
        t: int,
        expected: Mapping[str, NDArray[np.float64]] | None = None,
        override: Mapping[str, float] | None = None,
    ) -> float:
        """The objective at period t; `override` replaces the value of some variables (the
        systems layer counts what is sold instead of the demand)."""
        total = 0.0
        for weight, names in self._terms:
            prod = weight
            for name in names:
                if expected and name in expected:
                    prod *= float(expected[name][0])
                elif override and name in override:
                    prod *= finite(override[name])
                else:
                    prod *= finite(values[name][0, t])
            total += prod
        return total

    def charge(self, total: float, levels: Mapping[str, float]) -> float:
        """`total` minus the costs of the causal levers set away from their default."""
        costs = self._lever_costs
        for a, v in levels.items():
            known = costs.get(a)
            if known is not None:
                total -= known[0] * abs(v - known[1])
        return total

    # -- text interface --------------------------------------------------------------------
    def observe(self, state: EnvState) -> dict[str, Any]:
        t = state.t
        obs: dict[str, Any] = {
            "entity": state.entity,
            "period": self.panel.label(state.origin + t),
        }
        shows = self.shows
        for name in self.pre:
            if shows(name):
                obs[name] = _num(float(state.values[name][0, t]))
        for name in (*self.post, *self.causal_actions):
            if shows(name):
                value = float(state.values[name][0, t - 1])
                obs[f"{name}[t-1]"] = _num(value) if t > 0 else None
        for name in self.spec.names("exogenous", "covariate"):
            if shows(name):
                obs[name] = self._display(name, float(state.values[name][0, t]))
        return obs

    def _render_extra(self, state: EnvState) -> list[str]:
        """Lines shown before the actions (the event layer adds its own)."""
        return []

    def plain(self) -> TwinEnv:
        """The environment without an event layer: one-step semantics of the twin, used by
        the causal questions and the virtual experiments."""
        return self

    def _display(self, name: str, value: float) -> Any:
        levels = self.panel.categories.get(name)
        if levels and not np.isnan(value):
            return levels[int(value)]
        return _num(value)

    def render(self, state: EnvState) -> str:
        words = TEXT.get(self.lang, TEXT["en"])
        spec = self.spec
        lines = self.render_context(state)
        lines.append(f"{words['actions']}:")
        keep = self.default_action(state)
        for i in self.legal_actions(state):
            combo = self.action_table[i]
            tag = f" ({words['keep']})" if i == keep else ""
            lines.append(f"  {json.dumps({a: _num(v) for a, v in combo.items()})}{tag}")
        terms = " + ".join(f"{t.weight:g}·{'×'.join(t.variables)}" for t in spec.objective.terms)
        costs = ", ".join(
            f"{v.name} {words['cost']} {v.cost:g}" for v in spec.by_role("action") if v.cost
        )
        lines.append(f"{words['objective']} {terms}" + (f" ({costs})" if costs else ""))
        return "\n".join(lines)

    def render_context(self, state: EnvState) -> list[str]:
        """The rendered state before the actions: what this view shows."""
        words = TEXT.get(self.lang, TEXT["en"])
        spec = self.spec
        lines = [
            f"{words['domain']}: {spec.name}"
            + (f" — {spec.description}" if spec.description else "")
        ]
        period = self.panel.label(state.origin + state.t)
        lines.append(f"{words['entity']}: {state.entity} · {words['period']}: {period}")
        shown = [(n, 0) for n in self.pre if self.shows(n)]
        if state.t > 0:
            shown += [(n, 1) for n in (*self.post, *self.causal_actions) if self.shows(n)]
        if shown:
            lines.append(f"{words['state']}:")
        for name, back in shown:
            var = spec.variable(name)
            value = float(state.values[name][0, state.t - back])
            desc = f" — {var.description}" if var.description else ""
            unit = f" {var.unit}" if var.unit else ""
            when = f" ({words['previous']})" if back else ""
            lines.append(f"- {name}{when}: {_fmt(value)}{unit}{desc}")
        drivers = [n for n in spec.names("exogenous", "covariate") if self.shows(n)]
        if drivers:
            lines.append(f"{words['drivers']}:")
            for name in drivers:
                var = spec.variable(name)
                desc = f" — {var.description}" if var.description else ""
                shown = self._display(name, float(state.values[name][0, state.t]))
                lines.append(
                    f"- {name}: {shown if isinstance(shown, str) else _fmt(float(shown))}{desc}"
                )
        lines += self._render_extra(state)
        return lines


def _num(x: float) -> float | int | None:
    if np.isnan(x):
        return None
    return int(x) if float(x).is_integer() else round(float(x), 6)


def as_array(x: NDArray[np.float64]) -> list[float | int | None]:
    return [_num(float(v)) for v in x]
