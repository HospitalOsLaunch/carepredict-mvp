"""Structural causal model fitted on a panel: equations, identification, counterfactuals.

Each outcome or state Y has one structural equation on its declared parents (with lags):

- continuous / count: Y = b0 + sum_j b_j X_j + eps (ridge on standardized features);
- binary: Y = 1[U < sigmoid(b0 + sum_j b_j X_j)], U ~ U(0, 1) (L2 logistic).

Identification of a coefficient (an edge X -> Y):

- `experiment`: a randomized experiment on the action X with outcome Y. The coefficient is
  set so that the twin reproduces the experimental effect, mediators included, and the
  other coefficients of Y are refitted with it held fixed.
- `adjustment`: no declared latent variable is both a parent of Y and an ancestor of X in
  the time-unrolled graph. Regressing Y on its parents then identifies the mechanism under
  the declared graph (`assumed` when the graph is the unreviewed default).
- `prior`: confounded, with a declared coefficient range. The midpoint is used and the
  environment samples the range.
- `unidentified`: confounded, with no experiment and no prior. The observational
  coefficient is kept, flagged, and excluded from the verifiable exports by default.

Counterfactuals follow Pearl's abduction, action, prediction steps:

- linear equations: residuals are abducted exactly;
- binary equations: U is drawn in the interval consistent with the observed value. This is a
  monotonicity assumption, so the counterfactual is a draw, not a point.

A factual replay with the observed actions reproduces the data exactly.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .panel import Panel
from .spec import ENDOGENOUS, Experiment, TwinSpec

Values = dict[str, NDArray[np.float64]]
Policy = Callable[[int, Values], Mapping[str, NDArray[np.float64]]]
EffectKey = tuple[str, str, int]  # (target, source, lag)
SOURCES = ("experiment", "adjustment", "assumed", "prior", "unidentified")


@dataclass(frozen=True)
class Feature:
    source: str
    lag: int = 0
    level: int = -1  # one-hot level of a categorical source; -1 for a numeric source

    @property
    def label(self) -> str:
        base = self.source if self.level < 0 else f"{self.source}=={self.level}"
        return base if self.lag == 0 else f"{base}[t-{self.lag}]"


@dataclass
class Equation:
    target: str
    kind: str  # "linear" | "logistic"
    features: list[Feature]
    coef: NDArray[np.float64]
    intercept: float
    feature_means: NDArray[np.float64]
    se: NDArray[np.float64]
    observational: NDArray[np.float64]
    sources: list[str]
    sigma: float = 0.0
    n: int = 0
    bounds: tuple[float, float] | None = None
    max_lag: int = 0
    priors: dict[int, tuple[float, float]] = field(default_factory=dict)

    def index(self, source: str, lag: int = 0) -> int:
        for j, f in enumerate(self.features):
            if f.source == source and f.lag == lag and f.level < 0:
                return j
        raise KeyError(f"{self.target} has no parent {source} at lag {lag}")

    def finish(self, mean: NDArray[np.float64], noise: NDArray[np.float64]) -> NDArray[np.float64]:
        """Value of Y from its mean and its exogenous term (residual or uniform)."""
        if self.kind == "logistic":
            out: NDArray[np.float64] = (noise < _sigmoid(mean)).astype(np.float64)
            return out
        y = mean + noise
        if self.bounds is not None:
            y = np.clip(y, self.bounds[0], self.bounds[1])
        return y


@dataclass(frozen=True)
class ExperimentResult:
    spec: Experiment
    n_treated: int
    n_control: int
    mean_treated: float
    mean_control: float
    ate: float
    se: float
    rows_e: NDArray[np.int64]
    rows_t: NDArray[np.int64]
    arm: NDArray[np.float64]  # 1 treated, 0 control
    outcome: NDArray[np.float64]

    @classmethod
    def from_rows(
        cls,
        spec: Experiment,
        rows_e: NDArray[np.int64],
        rows_t: NDArray[np.int64],
        arm: NDArray[np.float64],
        outcome: NDArray[np.float64],
    ) -> ExperimentResult:
        """Difference in means with a Welch standard error."""
        yt, yc = outcome[arm == 1], outcome[arm == 0]
        if len(yt) < 2 or len(yc) < 2:
            raise ValueError(f"experiment {spec.name}: fewer than 2 rows in an arm")
        se = float(np.sqrt(yt.var(ddof=1) / len(yt) + yc.var(ddof=1) / len(yc)))
        mt, mc = float(yt.mean()), float(yc.mean())
        return cls(spec, len(yt), len(yc), mt, mc, mt - mc, se, rows_e, rows_t, arm, outcome)

    def before(self, period: int) -> ExperimentResult | None:
        """The same experiment restricted to periods before `period` (None if too small)."""
        keep = self.rows_t < period
        try:
            return ExperimentResult.from_rows(
                self.spec, self.rows_e[keep], self.rows_t[keep], self.arm[keep], self.outcome[keep]
            )
        except ValueError:
            return None

    @property
    def slope(self) -> float:
        return self.ate / (self.spec.treated - self.spec.control)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "action": self.spec.action,
            "outcome": self.spec.outcome,
            "randomized": self.spec.randomized,
            "levels": [self.spec.control, self.spec.treated],
            "n_treated": self.n_treated,
            "n_control": self.n_control,
            "ate": self.ate,
            "se": self.se,
            "ci95": [self.ate - 1.96 * self.se, self.ate + 1.96 * self.se],
        }


@dataclass
class Identification:
    target: str
    source: str
    lag: int
    label: str  # one of SOURCES
    estimate: float
    se: float
    observational: float
    confounders: list[str] = field(default_factory=list)
    experiment: dict[str, Any] | None = None
    prior: tuple[float, float] | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge": f"{self.source} -> {self.target}" + (f" (lag {self.lag})" if self.lag else ""),
            "source": self.source,
            "target": self.target,
            "lag": self.lag,
            "identification": self.label,
            "estimate": self.estimate,
            "se": self.se,
            "observational_estimate": self.observational,
            "confounders": self.confounders,
            "experiment": self.experiment,
            "prior": list(self.prior) if self.prior else None,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Identification:
        prior = d.get("prior")
        return cls(
            target=str(d["target"]),
            source=str(d["source"]),
            lag=int(d.get("lag", 0)),
            label=str(d["identification"]),
            estimate=float(d["estimate"]),
            se=float(d["se"]),
            observational=float(d["observational_estimate"]),
            confounders=list(d.get("confounders") or []),
            experiment=d.get("experiment"),
            prior=None if not prior else (float(prior[0]), float(prior[1])),
            notes=list(d.get("notes") or []),
        )


def _sigmoid(x: NDArray[np.float64]) -> NDArray[np.float64]:
    out: NDArray[np.float64] = 1.0 / (1.0 + np.exp(-np.clip(x, -35.0, 35.0)))
    return out


# -- graph analysis --------------------------------------------------------------------------
def confounded_parents(spec: TwinSpec, target: str) -> dict[tuple[str, int], list[str]]:
    """Parents (source, lag) of `target` that share a declared latent cause with it.

    A latent L with an edge L -> target (lag k) confounds the parent X at lag l when the
    node X[t-l] descends, in the time-unrolled graph, from L[t-k] or from one of its latent
    ancestors (a persistent shock L[t-k-1] -> L[t-k] also drives X[t-l])."""
    window = (spec.max_lag + 1) * max(len(spec.variables), 1)
    window = min(window, 64)
    out: dict[tuple[str, int], list[str]] = {}
    observed_parents = [e for e in spec.parents(target) if spec.variable(e.source).role != "latent"]
    for le in spec.parents(target):
        if spec.variable(le.source).role != "latent":
            continue
        start = (le.source, -le.lag)
        roots = {start}
        stack = [start]
        while stack:  # latent ancestors of L[t-k], within the window
            name, tau = stack.pop()
            for e in spec.edges:
                if e.target != name or spec.variable(e.source).role != "latent":
                    continue
                prev = (e.source, tau - e.lag)
                if prev[1] >= -window and prev not in roots:
                    roots.add(prev)
                    stack.append(prev)
        seen = set(roots)
        stack = list(roots)
        while stack:
            name, tau = stack.pop()
            for e in spec.edges:
                if e.source != name:
                    continue
                nxt = (e.target, tau + e.lag)
                if nxt[1] <= 0 and nxt[1] >= -window and nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        for pe in observed_parents:
            if (pe.source, -pe.lag) in seen:
                out.setdefault((pe.source, pe.lag), []).append(le.source)
    return out


# -- design matrices -------------------------------------------------------------------------
def _features(spec: TwinSpec, target: str, panel: Panel) -> list[Feature]:
    feats: list[Feature] = []
    for e in spec.parents(target):
        var = spec.variable(e.source)
        if var.role == "latent":
            continue
        if var.type == "categorical":
            levels = panel.categories.get(e.source)
            n_levels = len(levels) if levels else int(np.nanmax(panel.values[e.source])) + 1
            feats += [Feature(e.source, e.lag, k) for k in range(1, n_levels)]
        else:
            feats.append(Feature(e.source, e.lag))
    return feats


def _column(
    values: Values, f: Feature, ei: NDArray[np.int64], ti: NDArray[np.int64]
) -> NDArray[np.float64]:
    x = values[f.source][ei, ti - f.lag]
    if f.level >= 0:
        x = np.where(np.isnan(x), np.nan, (x == f.level).astype(np.float64))
    return x


def _matrix(
    values: Values, feats: Sequence[Feature], ei: NDArray[np.int64], ti: NDArray[np.int64]
) -> NDArray[np.float64]:
    out = np.empty((len(ei), len(feats)))
    for j, f in enumerate(feats):
        out[:, j] = _column(values, f, ei, ti)
    return out


def _matrix_at(values: Values, feats: Sequence[Feature], t: int, n: int) -> NDArray[np.float64]:
    """`_matrix` for every entity at one period (the simulation's inner loop): plain slices
    instead of fancy indexing, the same values."""
    out = np.empty((n, len(feats)))
    for j, f in enumerate(feats):
        x = values[f.source][:, t - f.lag]
        if f.level >= 0:
            x = np.where(np.isnan(x), np.nan, (x == f.level).astype(np.float64))
        out[:, j] = x
    return out


def _impute(x: NDArray[np.float64], means: NDArray[np.float64]) -> NDArray[np.float64]:
    out: NDArray[np.float64] = np.where(np.isnan(x), means[None, :], x)
    return out


def _cluster_cov(
    bread: NDArray[np.float64], scores: NDArray[np.float64], groups: NDArray[np.int64], k: int
) -> NDArray[np.float64]:
    """Cluster-robust sandwich covariance (clusters = entities; rows when fewer than 5)."""
    n = len(groups)
    uniq = np.unique(groups)
    if len(uniq) < 5:
        meat = scores.T @ scores
        factor = n / max(n - k, 1)
    else:
        summed = np.zeros((len(uniq), scores.shape[1]))
        np.add.at(summed, np.searchsorted(uniq, groups), scores)
        meat = summed.T @ summed
        g = len(uniq)
        factor = g / (g - 1) * (n - 1) / max(n - k, 1)
    out: NDArray[np.float64] = factor * bread @ meat @ bread
    return out


def fit_linear(
    x: NDArray[np.float64],
    y: NDArray[np.float64],
    groups: NDArray[np.int64],
    ridge: float,
    fixed: Mapping[int, float] | None = None,
) -> tuple[NDArray[np.float64], float, NDArray[np.float64], float]:
    """Ridge regression on standardized columns, with some coefficients held fixed.
    Returns (coef, intercept, se, sigma) on the raw scale; fixed coefficients have se 0."""
    n, k = x.shape
    fixed = dict(fixed or {})
    free = [j for j in range(k) if j not in fixed]
    offset = np.zeros(n)
    for j, c in fixed.items():
        offset += c * x[:, j]
    z = x[:, free]
    mu, sd = z.mean(axis=0), z.std(axis=0)
    sd = np.where(sd > 1e-12, sd, 1.0)
    zs = (z - mu) / sd
    target = y - offset
    ym = target.mean()
    a = zs.T @ zs + ridge * n * np.eye(len(free))
    b = np.linalg.solve(a, zs.T @ (target - ym)) if free else np.zeros(0)
    coef = np.zeros(k)
    for j, c in fixed.items():
        coef[j] = c
    coef[free] = b / sd
    intercept = float(ym - mu @ (b / sd)) if free else float(ym)
    resid = y - intercept - x @ coef
    sigma = float(np.sqrt(np.sum(resid**2) / max(n - len(free) - 1, 1)))
    se = np.zeros(k)
    if free:
        bread = np.linalg.inv(a)
        cov = _cluster_cov(bread, zs * resid[:, None], groups, len(free) + 1)
        se[free] = np.sqrt(np.maximum(np.diag(cov), 0.0)) / sd
    return coef, intercept, se, sigma


def fit_logistic(
    x: NDArray[np.float64],
    y: NDArray[np.float64],
    groups: NDArray[np.int64],
    ridge: float,
    fixed: Mapping[int, float] | None = None,
) -> tuple[NDArray[np.float64], float, NDArray[np.float64]]:
    """L2 logistic regression by Newton steps (intercept unpenalized), some coefficients
    held fixed. Returns (coef, intercept, se) on the raw scale."""
    n, k = x.shape
    fixed = dict(fixed or {})
    free = [j for j in range(k) if j not in fixed]
    offset = np.zeros(n)
    for j, c in fixed.items():
        offset += c * x[:, j]
    z = x[:, free]
    mu, sd = z.mean(axis=0), z.std(axis=0)
    sd = np.where(sd > 1e-12, sd, 1.0)
    z1 = np.column_stack([np.ones(n), (z - mu) / sd])
    pen = ridge * n * np.diag([0.0] + [1.0] * len(free))
    w = np.zeros(len(free) + 1)
    rate = float(np.clip(y.mean(), 1e-6, 1 - 1e-6))
    w[0] = math.log(rate / (1 - rate))
    hessian = np.eye(len(free) + 1)
    for _ in range(100):
        p = _sigmoid(offset + z1 @ w)
        grad = z1.T @ (y - p) - pen @ w
        hessian = z1.T @ (z1 * (p * (1 - p))[:, None]) + pen + 1e-9 * np.eye(len(w))
        step = np.linalg.solve(hessian, grad)
        w += step
        if np.max(np.abs(step)) < 1e-9:
            break
    p = _sigmoid(offset + z1 @ w)
    coef = np.zeros(k)
    for j, c in fixed.items():
        coef[j] = c
    coef[free] = w[1:] / sd
    intercept = float(w[0] - mu @ (w[1:] / sd))
    se = np.zeros(k)
    if free:
        bread = np.asarray(np.linalg.inv(hessian), dtype=np.float64)
        cov = _cluster_cov(bread, z1 * (y - p)[:, None], groups, len(w))
        se[free] = np.sqrt(np.maximum(np.diag(cov)[1:], 0.0)) / sd
    return coef, intercept, se


def _fit_equation(
    spec: TwinSpec, panel: Panel, target: str, stop: int, ridge: float
) -> tuple[Equation, tuple[NDArray[np.int64], NDArray[np.int64]]]:
    var = spec.variable(target)
    feats = _features(spec, target, panel)
    max_lag = max((f.lag for f in feats), default=0)
    grid_e, grid_t = np.meshgrid(np.arange(panel.E), np.arange(max_lag, stop), indexing="ij")
    ei, ti = grid_e.ravel(), grid_t.ravel()
    y = panel.values[target][ei, ti]
    ok = ~np.isnan(y)
    ei, ti, y = ei[ok], ti[ok], y[ok]
    if len(y) < len(feats) + 2:
        raise ValueError(f"{target}: {len(y)} usable rows for {len(feats)} parents")
    x = _matrix(panel.values, feats, ei, ti)
    means = np.nanmean(x, axis=0) if feats else np.zeros(0)
    means = np.where(np.isnan(means), 0.0, means)
    x = _impute(x, means)
    kind = "logistic" if var.type == "binary" else "linear"
    if kind == "logistic":
        coef, intercept, se = fit_logistic(x, y, ei, ridge)
        sigma = 0.0
    else:
        coef, intercept, se, sigma = fit_linear(x, y, ei, ridge)
    bounds = var.bounds
    if bounds is None and var.type == "count":
        bounds = (0.0, math.inf)
    eq = Equation(
        target=target,
        kind=kind,
        features=feats,
        coef=coef,
        intercept=intercept,
        feature_means=means,
        se=se,
        observational=coef.copy(),
        sources=["adjustment"] * len(feats),
        sigma=sigma,
        n=len(y),
        bounds=bounds,
        max_lag=max_lag,
    )
    return eq, (ei, ti)


# -- the model -------------------------------------------------------------------------------
class CausalTwin:
    def __init__(self, spec: TwinSpec, equations: dict[str, Equation]) -> None:
        self.spec = spec
        self.equations = equations
        self.order = tuple(t for t in spec.endogenous_order if t in equations)
        self.identification: list[Identification] = []
        self.experiments: list[dict[str, Any]] = []
        self.notes: list[str] = []
        # observed decision behaviour (for synthetic contexts only, never for effects)
        self.behaviour: dict[str, Equation] = {}
        self.action_quantiles: dict[str, NDArray[np.float64]] = {}

    @property
    def max_lag(self) -> int:
        eqs = [*self.equations.values(), *self.behaviour.values()]
        return max((eq.max_lag for eq in eqs), default=0)

    def sample_actions(
        self, values: Values, t: int, rng: np.random.Generator
    ) -> dict[str, NDArray[np.float64]]:
        """Actions drawn from the observed behaviour at period t (all entities): the
        fitted behaviour equation when the action has observed parents, its marginal
        distribution otherwise. Reproduces observed-confounding patterns in synthetic
        contexts; latent drivers of past decisions are not reproduced."""
        E = next(iter(values.values())).shape[0]
        ei, ti = np.arange(E), np.full(E, t)
        out: dict[str, NDArray[np.float64]] = {}
        for action in self.spec.names("action"):
            eq = self.behaviour.get(action)
            if eq is not None:
                m = self.mean(eq, values, ei, ti)
                if eq.kind == "logistic":
                    out[action] = (rng.uniform(size=E) < _sigmoid(m)).astype(np.float64)
                else:
                    draw = np.asarray(rng.normal(0.0, eq.sigma, size=E), dtype=np.float64)
                    out[action] = eq.finish(m, draw)
            elif action in self.action_quantiles:
                q = self.action_quantiles[action]
                u = rng.uniform(size=E)
                out[action] = np.asarray(
                    np.interp(u, np.linspace(0, 1, len(q)), q), dtype=np.float64
                )
            else:
                out[action] = np.full(E, self.default_level(action))
        return out

    # -- fitting -----------------------------------------------------------------------------
    @classmethod
    def fit(
        cls,
        spec: TwinSpec,
        panel: Panel,
        experiments: Sequence[ExperimentResult] = (),
        ridge: float = 1e-4,
        train_until: int | None = None,
    ) -> CausalTwin:
        """Fit every equation on periods before `train_until` (all periods by default),
        then apply experiments and priors to confounded or experimented edges."""
        stop = panel.T if train_until is None else train_until
        equations: dict[str, Equation] = {}
        rows: dict[str, tuple[NDArray[np.int64], NDArray[np.int64]]] = {}
        for target in spec.endogenous_order:
            equations[target], rows[target] = _fit_equation(spec, panel, target, stop, ridge)
        twin = cls(spec, equations)
        for action in spec.names("action"):
            observed = [e for e in spec.parents(action) if spec.variable(e.source).role != "latent"]
            if observed:
                twin.behaviour[action] = _fit_equation(spec, panel, action, stop, ridge)[0]
            x = panel.values[action][:, :stop]
            x = x[~np.isnan(x)]
            if len(x):
                twin.action_quantiles[action] = np.quantile(x, np.linspace(0, 1, 21))
        twin._identify(panel, experiments, rows, ridge)
        return twin

    def _refit(
        self,
        panel: Panel,
        eq: Equation,
        rows: tuple[NDArray[np.int64], NDArray[np.int64]],
        ridge: float,
        fixed: Mapping[int, float],
    ) -> None:
        ei, ti = rows
        y = panel.values[eq.target][ei, ti]
        x = _impute(_matrix(panel.values, eq.features, ei, ti), eq.feature_means)
        if eq.kind == "logistic":
            eq.coef, eq.intercept, se = fit_logistic(x, y, ei, ridge, fixed)
        else:
            eq.coef, eq.intercept, se, eq.sigma = fit_linear(x, y, ei, ridge, fixed)
        keep = set(fixed)
        eq.se = np.where([j in keep for j in range(len(se))], eq.se, se)

    def _identify(
        self,
        panel: Panel,
        experiments: Sequence[ExperimentResult],
        rows: Mapping[str, tuple[NDArray[np.int64], NDArray[np.int64]]],
        ridge: float,
    ) -> None:
        spec = self.spec
        default = "assumed" if spec.default_graph else "adjustment"
        by_edge = {(x.spec.outcome, x.spec.action): x for x in experiments if x.spec.randomized}
        self.experiments = [x.summary() for x in experiments]
        for x in experiments:
            if not x.spec.randomized:
                self.notes.append(
                    f"experiment {x.spec.name} is not randomized: reported, not used to "
                    "identify an effect"
                )
        for target in self.order:
            eq = self.equations[target]
            confounded = confounded_parents(spec, target)
            fixed: dict[int, float] = {}
            labels: dict[int, Identification] = {}
            for j, f in enumerate(eq.features):
                edge = next(
                    e for e in spec.parents(target) if e.source == f.source and e.lag == f.lag
                )
                conf = confounded.get((f.source, f.lag), [])
                ident = Identification(
                    target,
                    f.source,
                    f.lag,
                    default,
                    float(eq.coef[j]),
                    float(eq.se[j]),
                    float(eq.observational[j]),
                    confounders=list(conf),
                    prior=edge.prior,
                )
                experiment = by_edge.get((target, f.source)) if f.lag == 0 else None
                if experiment is not None and f.level < 0:
                    ident.label = "experiment"
                    ident.experiment = experiment.summary()
                    value = self._calibrate(panel, eq, j, experiment, rows[target], ridge, fixed)
                    if value is None:
                        ident.label = "unidentified" if conf else default
                        ident.notes.append("calibration on the experiment failed")
                    else:
                        fixed[j] = value
                        eq.se[j] = abs(
                            experiment.se / (experiment.spec.treated - experiment.spec.control)
                        )
                elif conf and edge.prior is not None and f.level < 0:
                    ident.label = "prior"
                    fixed[j] = 0.5 * (edge.prior[0] + edge.prior[1])
                    eq.priors[j] = edge.prior
                    eq.se[j] = (edge.prior[1] - edge.prior[0]) / math.sqrt(12.0)
                elif conf:
                    ident.label = "unidentified"
                    ident.notes.append(
                        "confounded by " + ", ".join(conf) + ": observational association only"
                    )
                labels[j] = ident
            if fixed:
                self._refit(panel, eq, rows[target], ridge, fixed)
            for j, ident in labels.items():
                eq.sources[j] = ident.label
                ident.estimate, ident.se = float(eq.coef[j]), float(eq.se[j])
                if spec.variable(ident.source).role == "action" or ident.label != default:
                    self.identification.append(ident)

    def _calibrate(
        self,
        panel: Panel,
        eq: Equation,
        j: int,
        experiment: ExperimentResult,
        rows: tuple[NDArray[np.int64], NDArray[np.int64]],
        ridge: float,
        fixed: Mapping[int, float],
    ) -> float | None:
        """Coefficient of feature j such that the twin's effect of the experimental contrast
        on the experiment rows equals the experimental effect (bisection)."""
        x = experiment
        lo_level, hi_level, target = x.spec.control, x.spec.treated, x.ate
        if hi_level < lo_level:
            lo_level, hi_level, target = hi_level, lo_level, -target

        def effect(c: float) -> float:
            self._refit(panel, eq, rows, ridge, {**fixed, j: c})
            ei, ti = x.rows_e, x.rows_t
            high = self.one_period(panel.values, ei, ti, {x.spec.action: hi_level})
            low = self.one_period(panel.values, ei, ti, {x.spec.action: lo_level})
            return float(np.mean(high[x.spec.outcome] - low[x.spec.outcome]))

        c0 = float(eq.observational[j])
        y = panel.values[eq.target]
        a = panel.values[x.spec.action]
        span = float(np.nanstd(y)) / max(float(np.nanstd(a)), 1e-9)
        width = 10.0 * (abs(c0) + span + 1e-9)
        lo, hi = c0 - width, c0 + width
        f_lo, f_hi = effect(lo), effect(hi)
        for _ in range(12):
            if f_lo <= target <= f_hi:
                break
            width *= 4.0
            lo, hi = c0 - width, c0 + width
            f_lo, f_hi = effect(lo), effect(hi)
        else:
            self._refit(panel, eq, rows, ridge, fixed)
            return None
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            if effect(mid) < target:
                lo = mid
            else:
                hi = mid
            if hi - lo < 1e-10 * (1.0 + abs(mid)):
                break
        return 0.5 * (lo + hi)

    # -- evaluation --------------------------------------------------------------------------
    def mean(
        self, eq: Equation, values: Values, ei: NDArray[np.int64], ti: NDArray[np.int64]
    ) -> NDArray[np.float64]:
        x = _impute(_matrix(values, eq.features, ei, ti), eq.feature_means)
        out: NDArray[np.float64] = eq.intercept + x @ eq.coef
        return out

    def one_period(
        self,
        values: Values,
        ei: NDArray[np.int64],
        ti: NDArray[np.int64],
        interventions: Mapping[str, float],
    ) -> dict[str, NDArray[np.float64]]:
        """Expected endogenous values at the rows (ei, ti) under interventions on that
        period, past values held at their observed level (probabilities for binary
        variables). Used for experiment calibration and rung-2 questions."""
        current = {k: v[ei, ti].copy() for k, v in values.items()}
        for name, level in interventions.items():
            current[name] = np.full(len(ei), float(level))
        for target in self.order:
            eq = self.equations[target]
            cols = []
            for f in eq.features:
                base = current[f.source] if f.lag == 0 else values[f.source][ei, ti - f.lag]
                if f.level >= 0:
                    base = np.where(np.isnan(base), np.nan, (base == f.level).astype(np.float64))
                cols.append(base)
            x = np.column_stack(cols) if cols else np.zeros((len(ei), 0))
            m = eq.intercept + _impute(x, eq.feature_means) @ eq.coef
            if eq.kind == "logistic":
                current[target] = _sigmoid(m)
            else:
                resid = values[target][ei, ti] - self.mean(eq, values, ei, ti)
                y = m + np.nan_to_num(resid)
                current[target] = np.clip(y, *eq.bounds) if eq.bounds else y
        return current

    def abduct(self, panel: Panel, rng: np.random.Generator) -> Values:
        """Exogenous terms consistent with the observed data (NaN where Y is missing)."""
        noise: Values = {}
        E, T = panel.E, panel.T
        for target in self.order:
            eq = self.equations[target]
            out = np.full((E, T), np.nan)
            grid_e, grid_t = np.meshgrid(np.arange(E), np.arange(eq.max_lag, T), indexing="ij")
            ei, ti = grid_e.ravel(), grid_t.ravel()
            y = panel.values[target][ei, ti]
            m = self.mean(eq, panel.values, ei, ti)
            if eq.kind == "logistic":
                p = _sigmoid(m)
                u = rng.uniform(size=len(y))
                draw = np.where(y >= 0.5, u * p, p + u * (1 - p))
                out[ei, ti] = np.where(np.isnan(y), np.nan, draw)
            else:
                out[ei, ti] = y - m
            noise[target] = out
        return noise

    @property
    def pre_decision(self) -> tuple[str, ...]:
        """Endogenous variables that no action of the same period can affect: they are
        realized, and observable, before the decision."""
        actions = set(self.spec.names("action"))
        reached = set(actions)
        for target in self.order:  # topological: parents first
            eq = self.equations[target]
            if any(f.lag == 0 and f.source in reached for f in eq.features):
                reached.add(target)
        return tuple(t for t in self.order if t not in reached)

    def step(
        self,
        values: Values,
        noise: Values,
        t: int,
        rng: np.random.Generator,
        effects: Mapping[EffectKey, float] | None = None,
        targets: Sequence[str] | None = None,
        probabilities: dict[str, NDArray[np.float64]] | None = None,
    ) -> None:
        """Compute the endogenous variables at period t (all, or `targets` in model order),
        for all entities, in place. Success probabilities of binary variables are stored
        in `probabilities` when given."""
        E = next(iter(values.values())).shape[0]
        chosen = self.order if targets is None else tuple(x for x in self.order if x in targets)
        for target in chosen:
            eq = self.equations[target]
            coef = eq.coef
            if effects:
                coef = coef.copy()
                for (tgt, src, lag), value in effects.items():
                    if tgt == target:
                        coef[eq.index(src, lag)] = value
            x = _impute(_matrix_at(values, eq.features, t, E), eq.feature_means)
            m = eq.intercept + x @ coef
            u = noise[target][:, t]
            if eq.kind == "logistic":
                u = np.where(np.isnan(u), rng.uniform(size=E), u)
                if probabilities is not None:
                    probabilities[target] = _sigmoid(m)
            elif not np.isfinite(u).all():
                u = np.nan_to_num(u)
            values[target][:, t] = eq.finish(m, u)

    def simulate(
        self,
        values: Values,
        noise: Values,
        start: int,
        stop: int,
        rng: np.random.Generator,
        interventions: Mapping[str, float | NDArray[np.float64]] | None = None,
        policy: Policy | None = None,
        effects: Mapping[EffectKey, float] | None = None,
    ) -> Values:
        """Run periods [start, stop) in place: actions come from `interventions` (do), then
        `policy`, then the values already present (observed actions)."""
        if start < self.max_lag:
            raise ValueError(f"simulation must start at period {self.max_lag} or later")
        for t in range(start, stop):
            if policy is not None:
                for name, chosen in policy(t, values).items():
                    values[name][:, t] = chosen
            for name, level in (interventions or {}).items():
                arr = np.asarray(level, dtype=np.float64)
                values[name][:, t] = arr[:, t] if arr.ndim == 2 else arr
            for a in self.spec.names("action"):
                col = values[a][:, t]
                if np.isnan(col).any():
                    values[a][:, t] = np.where(np.isnan(col), self.default_level(a), col)
            self.step(values, noise, t, rng, effects)
        return values

    def default_level(self, action: str) -> float:
        var = self.spec.variable(action)
        return 0.0 if var.default is None else var.default

    def counterfactual(
        self,
        panel: Panel,
        interventions: Mapping[str, float | NDArray[np.float64]],
        start: int,
        stop: int,
        seed: int = 0,
        noise: Values | None = None,
    ) -> tuple[Values, Values]:
        """Factual replay and counterfactual trajectories over [start, stop), sharing the
        abducted exogenous terms."""
        rng = np.random.default_rng(seed)
        noise = self.abduct(panel, rng) if noise is None else noise
        factual = self.simulate(
            panel.copy_values(), noise, start, stop, np.random.default_rng(seed)
        )
        cf = self.simulate(
            panel.copy_values(), noise, start, stop, np.random.default_rng(seed), interventions
        )
        return factual, cf

    def effect(
        self,
        panel: Panel,
        action: str,
        treated: float,
        control: float,
        outcome: str,
        start: int,
        stop: int,
        seed: int = 0,
    ) -> float:
        """Average effect on `outcome` over [start, stop) of do(action = treated) versus
        do(action = control) on every entity and period of the window."""
        rng = np.random.default_rng(seed)
        noise = self.abduct(panel, rng)
        hi = self.simulate(
            panel.copy_values(), noise, start, stop, np.random.default_rng(seed), {action: treated}
        )
        lo = self.simulate(
            panel.copy_values(), noise, start, stop, np.random.default_rng(seed), {action: control}
        )
        return float(np.nanmean(hi[outcome][:, start:stop] - lo[outcome][:, start:stop]))

    def residual_covariance(self, panel: Panel) -> tuple[list[str], NDArray[np.float64]]:
        """Covariance of the linear residuals (aggregate, safe to export)."""
        names = [t for t in self.order if self.equations[t].kind == "linear"]
        if not names:
            return [], np.zeros((0, 0))
        noise = self.abduct(panel, np.random.default_rng(0))
        stacked = np.stack([noise[n].ravel() for n in names], axis=1)
        ok = ~np.isnan(stacked).any(axis=1)
        if ok.sum() < 3:
            return names, np.diag([self.equations[n].sigma ** 2 for n in names])
        return names, np.atleast_2d(np.cov(stacked[ok], rowvar=False))

    # -- serialization -----------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec.to_dict(),
            "equations": {t: _equation_dict(eq) for t, eq in self.equations.items()},
            "behaviour": {a: _equation_dict(eq) for a, eq in self.behaviour.items()},
            "action_quantiles": {a: q.tolist() for a, q in self.action_quantiles.items()},
            "identification": [i.to_dict() for i in self.identification],
            "experiments": self.experiments,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, spec: TwinSpec, data: Mapping[str, Any]) -> CausalTwin:
        equations = {t: _equation_from(t, d) for t, d in data["equations"].items()}
        twin = cls(spec, equations)
        twin.behaviour = {a: _equation_from(a, d) for a, d in data.get("behaviour", {}).items()}
        twin.action_quantiles = {
            a: np.asarray(q, dtype=np.float64) for a, q in data.get("action_quantiles", {}).items()
        }
        twin.experiments = list(data.get("experiments", []))
        twin.notes = list(data.get("notes", []))
        twin.identification = [Identification.from_dict(i) for i in data.get("identification", [])]
        return twin

    def equations_table(self) -> list[dict[str, Any]]:
        out = []
        for t in self.order:
            eq = self.equations[t]
            for j, f in enumerate(eq.features):
                out.append(
                    {
                        "target": t,
                        "parent": f.label,
                        "coef": float(eq.coef[j]),
                        "se": float(eq.se[j]),
                        "observational": float(eq.observational[j]),
                        "identification": eq.sources[j],
                    }
                )
        return out


def _equation_dict(eq: Equation) -> dict[str, Any]:
    return {
        "kind": eq.kind,
        "features": [[f.source, f.lag, f.level] for f in eq.features],
        "coef": eq.coef.tolist(),
        "intercept": eq.intercept,
        "feature_means": eq.feature_means.tolist(),
        "se": eq.se.tolist(),
        "observational": eq.observational.tolist(),
        "sources": eq.sources,
        "sigma": eq.sigma,
        "n": eq.n,
        "bounds": None if eq.bounds is None else [eq.bounds[0], _finite(eq.bounds[1])],
        "max_lag": eq.max_lag,
        "priors": {str(j): list(p) for j, p in eq.priors.items()},
    }


def _equation_from(target: str, d: Mapping[str, Any]) -> Equation:
    bounds = d.get("bounds")
    return Equation(
        target=target,
        kind=d["kind"],
        features=[Feature(str(s), int(lag), int(lv)) for s, lag, lv in d["features"]],
        coef=np.asarray(d["coef"], dtype=np.float64),
        intercept=float(d["intercept"]),
        feature_means=np.asarray(d["feature_means"], dtype=np.float64),
        se=np.asarray(d["se"], dtype=np.float64),
        observational=np.asarray(d["observational"], dtype=np.float64),
        sources=list(d["sources"]),
        sigma=float(d["sigma"]),
        n=int(d["n"]),
        bounds=None if bounds is None else (float(bounds[0]), _inf(bounds[1])),
        max_lag=int(d["max_lag"]),
        priors={int(j): (float(p[0]), float(p[1])) for j, p in d.get("priors", {}).items()},
    )


def _finite(x: float) -> float | None:
    return None if math.isinf(x) else x


def _inf(x: float | None) -> float:
    return math.inf if x is None else float(x)


def endogenous(spec: TwinSpec) -> tuple[str, ...]:
    return spec.names(*ENDOGENOUS)
