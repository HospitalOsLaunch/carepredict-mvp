"""What the context alone allows: a reference estimator on the rows a question shows.

A rung-2 or rung-3 answer comes from the twin, fitted on all the data and its experiments.
The question shows a small sample. `context_answer` is what a careful analyst gets from that
sample with the declared graph: a regression of the outcome on its observed parents (least
squares, or a ridge logistic regression for a binary outcome), effects carried through observed
mediators, then the same contrast or abduction as the twin.

`context_identifiable` is false when a parent of the action that the table does not show also
reaches the outcome: no adjustment on the table removes that bias (an unobserved confounder).

Graded with the item's own tolerance, these answers give the ceiling a model can reach from the
context, and show which items reward knowledge the prompt does not contain.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from .scm import _sigmoid
from .spec import TwinSpec

Values = Mapping[str, float]


@dataclass
class Fit:
    """A regression of one variable on its observed parents, in the table's raw units."""

    target: str
    kind: str  # "linear" | "logistic"
    terms: list[tuple[str, int | None]]  # (parent, category code) or (parent, None)
    coef: NDArray[np.float64]  # intercept first

    def mean(self, values: Values) -> float:
        x = [1.0]
        for source, code in self.terms:
            v = float(values[source])
            x.append(float(round(v) == code) if code is not None else v)
        return float(np.dot(self.coef, np.array(x)))

    def slope(self, source: str) -> float:
        """Coefficient of a numeric parent (0 when absent)."""
        for j, (s, code) in enumerate(self.terms):
            if s == source and code is None:
                return float(self.coef[j + 1])
        return 0.0


def _parents(spec: TwinSpec, target: str, shown: set[str]) -> list[str]:
    return [e.source for e in spec.edges if e.target == target and e.lag == 0 and e.source in shown]


def _fit(
    spec: TwinSpec,
    rows: Sequence[Values],
    target: str,
    shown: set[str],
    categorical: set[str],
    logistic: bool,
) -> Fit | None:
    parents = _parents(spec, target, shown)
    keep = [r for r in rows if all(np.isfinite(r.get(c, np.nan)) for c in [target, *parents])]
    if len(keep) < 3:
        return None
    terms: list[tuple[str, int | None]] = []
    for p in parents:
        if p in categorical:
            codes = sorted({round(r[p]) for r in keep})
            terms.extend((p, c) for c in codes[1:])
        else:
            terms.append((p, None))
    x = np.ones((len(keep), len(terms) + 1))
    for j, (p, code) in enumerate(terms):
        col = np.array([r[p] for r in keep], dtype=float)
        x[:, j + 1] = (np.round(col) == code).astype(float) if code is not None else col
    y = np.array([r[target] for r in keep], dtype=float)
    if not logistic:
        coef = np.linalg.lstsq(x, y, rcond=None)[0]
        return Fit(target, "linear", terms, coef)
    return Fit(target, "logistic", terms, _logit(x, y))


def _logit(
    x: NDArray[np.float64], y: NDArray[np.float64], ridge: float = 1.0
) -> NDArray[np.float64]:
    """Ridge logistic regression by Newton steps on standardized columns."""
    mu = x[:, 1:].mean(axis=0)
    sd = x[:, 1:].std(axis=0)
    sd[sd == 0] = 1.0
    z = np.column_stack([np.ones(len(x)), (x[:, 1:] - mu) / sd])
    penalty = np.full(z.shape[1], ridge)
    penalty[0] = 1e-3
    beta = np.zeros(z.shape[1])
    for _ in range(50):
        p = _sigmoid(z @ beta)
        w = p * (1.0 - p)
        grad = z.T @ (y - p) - penalty * beta
        hess = (z * w[:, None]).T @ z + np.diag(penalty)
        step = np.linalg.solve(hess, grad)
        beta = beta + step
        if np.max(np.abs(step)) < 1e-8:
            break
    slope = beta[1:] / sd
    return np.concatenate([[beta[0] - float(np.dot(slope, mu))], slope])


def _reaches(spec: TwinSpec, start: str, goal: str, avoid: str) -> bool:
    """A directed path of same-period edges from `start` to `goal` that avoids `avoid`."""
    seen, stack = {start}, [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        for e in spec.edges:
            if e.source == node and e.lag == 0 and e.target != avoid and e.target not in seen:
                seen.add(e.target)
                stack.append(e.target)
    return False


@dataclass
class ContextOracle:
    """Answers to the rung-2 and rung-3 questions from the rows shown alone."""

    action: str
    outcome: str
    binary_action: bool
    rows: Sequence[Values]
    fits: dict[str, Fit]  # outcome and observed mediators
    mediators: list[str]  # topological order
    identifiable: bool

    def _shifted(self, values: Values, level: float) -> dict[str, float]:
        """The row's values with the action set to `level` and observed mediators moved by
        their fitted linear response (their own noise held)."""
        out = dict(values)
        delta = {self.action: level - float(values[self.action])}
        out[self.action] = level
        for m in self.mediators:
            fit = self.fits[m]
            d = sum(fit.slope(p) * delta[p] for p in delta)
            delta[m] = d
            out[m] = float(values[m]) + d
        return out

    def _value(self, values: Values) -> float:
        fit = self.fits[self.outcome]
        m = fit.mean(values)
        return float(_sigmoid(np.array([m]))[0]) if fit.kind == "logistic" else m

    def intervention(self, low: float, high: float) -> float:
        effects = [
            self._value(self._shifted(r, high)) - self._value(self._shifted(r, low))
            for r in self.rows
        ]
        return float(np.mean(effects)) / (1.0 if self.binary_action else high - low)

    def counterfactual(self, row: int, alt: float) -> float:
        values = self.rows[row]
        fit = self.fits[self.outcome]
        shifted = self._shifted(values, alt)
        if fit.kind == "linear":
            return float(values[self.outcome]) + fit.mean(shifted) - fit.mean(values)
        p_f, p_a = self._value(values), self._value(shifted)
        if values[self.outcome] >= 0.5:
            return min(p_a, p_f) / max(p_f, 1e-12)
        return max(p_a - p_f, 0.0) / max(1.0 - p_f, 1e-12)


def context_oracle(
    spec: TwinSpec,
    order: Sequence[str],
    rows: Sequence[Values],
    shown: Sequence[str],
    categorical: set[str],
    logistic: set[str],
    action: str,
    outcome: str,
) -> ContextOracle | None:
    """The reference estimator for one (action, outcome) on one table; None when the
    outcome or a mediator cannot be fitted on the rows (too few complete rows, or a binary
    mediator)."""
    seen = set(shown)
    hidden = [
        e.source for e in spec.edges if e.target == action and e.lag == 0 and e.source not in seen
    ]
    identifiable = not any(_reaches(spec, h, outcome, action) for h in hidden)
    mediators = [
        v
        for v in order
        if v not in (action, outcome)
        and v in seen
        and _reaches(spec, action, v, outcome)
        and _reaches(spec, v, outcome, action)
    ]
    fits: dict[str, Fit] = {}
    for target in [*mediators, outcome]:
        if target in mediators and target in logistic:
            return None
        fit = _fit(spec, rows, target, seen, categorical, target in logistic)
        if fit is None:
            return None
        fits[target] = fit
    return ContextOracle(
        action=action,
        outcome=outcome,
        binary_action=spec.variable(action).type == "binary",
        rows=rows,
        fits=fits,
        mediators=mediators,
        identifiable=identifiable,
    )
