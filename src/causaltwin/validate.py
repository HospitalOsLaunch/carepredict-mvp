"""Validation of a fitted twin: is it faithful, and are its effects credible?

1. **Temporal holdout**: fit before a cutoff, then measure on the later periods:
   - one-step-ahead error against two naive references: persistence and the training mean;
   - multi-step error of a free simulation, with observed actions and drivers and noise at
     zero.
2. **Refutations** of each action -> outcome effect, in the spirit of DoWhy:
   - placebo: the action is permuted within each entity, so its estimate should vanish;
   - random common cause: an added random parent should not move the estimate;
   - entity subsets: the spread of the estimate across random 80 % subsets of entities.
3. **Experiments versus observation**: the observational estimate is compared with the
   experimental one. A gap above 2 standard errors flags confounding that the graph did not
   declare.

The gate is informative, not a proof. A twin that passes still rests on its graph and on
its declared priors.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .panel import Panel
from .scm import CausalTwin, ExperimentResult
from .spec import Edge, TwinSpec, Variable

GATE_SKILL = 0.0  # one-step error must not exceed the best naive reference


def _mae(a: np.ndarray[Any, Any], b: np.ndarray[Any, Any]) -> float:
    ok = ~(np.isnan(a) | np.isnan(b))
    return float(np.mean(np.abs(a[ok] - b[ok]))) if ok.any() else float("nan")


def holdout(
    spec: TwinSpec,
    panel: Panel,
    experiments: Sequence[ExperimentResult] = (),
    train_share: float = 0.8,
    seed: int = 0,
) -> dict[str, Any]:
    """One-step and free-simulation errors on the periods after the cutoff."""
    if panel.T < 4:
        return {"skipped": "fewer than 4 periods: no temporal holdout"}
    cutoff = max(int(panel.T * train_share), 2)
    # experiments too: only their rows before the cutoff (no test-period information)
    restricted = [r for r in (x.before(cutoff) for x in experiments) if r is not None]
    twin = CausalTwin.fit(spec, panel, restricted, train_until=cutoff)
    start = max(cutoff, twin.max_lag)
    out: dict[str, Any] = {
        "cutoff_period": panel.label(cutoff),
        "test_periods": panel.T - start,
        "experiments_used": {x.spec.name: x.n_treated + x.n_control for x in restricted},
        "experiments_dropped": sorted(
            {x.spec.name for x in experiments} - {x.spec.name for x in restricted}
        ),
    }
    rows = {}
    E = panel.E
    grid_e, grid_t = np.meshgrid(np.arange(E), np.arange(start, panel.T), indexing="ij")
    ei, ti = grid_e.ravel(), grid_t.ravel()
    zero = {  # mean path for linear equations; fresh uniforms (NaN) for binary ones
        k: np.zeros_like(v) if twin.equations[k].kind == "linear" else np.full_like(v, np.nan)
        for k, v in twin.abduct(panel, np.random.default_rng(seed)).items()
    }
    free = twin.simulate(
        panel.copy_values(),
        zero,
        start,
        panel.T,
        np.random.default_rng(seed),
    )
    for target in twin.order:
        eq = twin.equations[target]
        y = panel.values[target][ei, ti]
        pred = twin.mean(eq, panel.values, ei, ti)
        if eq.kind == "logistic":
            pred = 1.0 / (1.0 + np.exp(-pred))
        train_mean = float(np.nanmean(panel.values[target][:, :cutoff]))
        persist = panel.values[target][ei, ti - 1] if ti.min() >= 1 else np.full_like(y, np.nan)
        twin_mae = _mae(pred, y)
        refs = {"mean": _mae(np.full_like(y, train_mean), y)}
        if spec.time:
            refs["persistence"] = _mae(persist, y)
        best = min(v for v in refs.values() if not np.isnan(v))
        sim = free[target][:, start:]
        if eq.kind == "logistic":  # simulated draws: compare the rates
            sim_err = abs(
                float(np.nanmean(sim)) - float(np.nanmean(panel.values[target][:, start:]))
            )
        else:
            sim_err = _mae(sim.ravel(), panel.values[target][:, start:].ravel())
        rows[target] = {
            "one_step_mae": twin_mae,
            "reference_mae": refs,
            "skill_vs_best_reference": 1.0 - twin_mae / best if best > 0 else None,
            "free_simulation_mae": sim_err,
            "passes": bool(twin_mae <= best * (1.0 - GATE_SKILL) + 1e-12),
        }
    out["targets"] = rows
    out["passes"] = all(r["passes"] for r in rows.values())
    return out


def _estimate(twin: CausalTwin, target: str, source: str) -> tuple[float, float]:
    eq = twin.equations[target]
    j = eq.index(source, 0)
    return float(eq.coef[j]), float(eq.se[j])


def action_edges(spec: TwinSpec) -> list[tuple[str, str]]:
    return [
        (e.source, e.target)
        for e in spec.edges
        if e.lag == 0
        and spec.variable(e.source).role == "action"
        and spec.variable(e.source).type != "categorical"
    ]


def refute(spec: TwinSpec, panel: Panel, repeats: int = 5, seed: int = 0) -> list[dict[str, Any]]:
    """Placebo, random common cause and subset checks for every action -> outcome edge
    (observational estimates: the experiments are left out on purpose)."""
    rng = np.random.default_rng(seed)
    base = CausalTwin.fit(spec, panel)
    out = []
    for source, target in action_edges(spec):
        est, se = _estimate(base, target, source)
        placebo = []
        for _ in range(repeats):
            values = panel.copy_values()
            shuffled = values[source].copy()
            if panel.T == 1:  # cross-section: permute across entities
                shuffled[:, 0] = rng.permutation(shuffled[:, 0])
            else:  # panel: permute over time within each entity
                for e in range(panel.E):
                    rng.shuffle(shuffled[e])
            values[source] = shuffled
            p = replace(panel, values=values)
            placebo.append(_estimate(CausalTwin.fit(spec, p), target, source)[0])
        noise_name = "_random_common_cause"
        values = panel.copy_values()
        values[noise_name] = rng.normal(size=(panel.E, panel.T))
        rcc_spec = replace(
            spec,
            variables=(*spec.variables, Variable(noise_name, "exogenous")),
            edges=(*spec.edges, Edge(noise_name, target), Edge(noise_name, source)),
        )
        rcc_est = _estimate(
            CausalTwin.fit(rcc_spec, replace(panel, values=values)), target, source
        )[0]
        subset = []
        if panel.E >= 5:
            for _ in range(repeats):
                keep = rng.choice(panel.E, size=max(int(0.8 * panel.E), 2), replace=False)
                subset.append(
                    _estimate(CausalTwin.fit(spec, panel.take(np.sort(keep))), target, source)[0]
                )
        scale = max(se, 1e-12)
        placebo_mean = float(np.mean(placebo))
        out.append(
            {
                "edge": f"{source} -> {target}",
                "estimate": est,
                "se": se,
                "placebo_mean": placebo_mean,
                "placebo_passes": bool(abs(placebo_mean) < 2.0 * scale + 0.1 * abs(est)),
                "random_common_cause_estimate": rcc_est,
                "random_common_cause_passes": bool(abs(rcc_est - est) < 2.0 * scale),
                "subset_sd": float(np.std(subset)) if subset else None,
            }
        )
    return out


def experiment_check(
    spec: TwinSpec, panel: Panel, experiments: Sequence[ExperimentResult]
) -> list[dict[str, Any]]:
    """Observational estimate (experiments ignored) against each randomized experiment."""
    if not experiments:
        return []
    observational = CausalTwin.fit(spec, panel)
    out: list[dict[str, Any]] = []
    for x in experiments:
        try:
            est, se = _estimate(observational, x.spec.outcome, x.spec.action)
        except KeyError:
            out.append({"experiment": x.spec.name, "note": "no direct edge in the graph"})
            continue
        slope = x.slope
        slope_se = abs(x.se / (x.spec.treated - x.spec.control))
        z = (est - slope) / max(float(np.hypot(se, slope_se)), 1e-12)
        out.append(
            {
                "experiment": x.spec.name,
                "edge": f"{x.spec.action} -> {x.spec.outcome}",
                "observational": est,
                "observational_se": se,
                "experimental": slope,
                "experimental_se": slope_se,
                "z": float(z),
                "confounding_flag": bool(abs(z) > 2.0),
                "randomized": x.spec.randomized,
            }
        )
    return out


def validate(
    spec: TwinSpec,
    panel: Panel,
    experiments: Sequence[ExperimentResult] = (),
    repeats: int = 5,
    seed: int = 0,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "holdout": holdout(spec, panel, experiments, seed=seed),
        "refutations": refute(spec, panel, repeats, seed),
        "experiments_vs_observation": experiment_check(spec, panel, experiments),
        "default_graph": spec.default_graph,
    }
    warnings = []
    if spec.default_graph:
        warnings.append("default graph: the no-confounding assumption was not reviewed")
    for r in report["refutations"]:
        if not r["placebo_passes"]:
            warnings.append(f"placebo fails for {r['edge']}")
        if not r["random_common_cause_passes"]:
            warnings.append(f"random common cause moves {r['edge']}")
    for c in report["experiments_vs_observation"]:
        if c.get("confounding_flag"):
            warnings.append(
                f"{c['edge']}: observation and experiment disagree (z = {c['z']:.1f}); "
                "the experiment is used"
            )
    holdout_report = report["holdout"]
    if isinstance(holdout_report, dict) and holdout_report.get("passes") is False:
        warnings.append("holdout: the twin does not beat a naive reference on every target")
    report["warnings"] = warnings
    return report
