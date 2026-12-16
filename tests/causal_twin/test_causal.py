"""Identification, calibration and counterfactuals against a known causal truth."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from causaltwin.panel import Panel
from causaltwin.pipeline import Prepared
from causaltwin.scm import CausalTwin, confounded_parents, fit_linear
from causaltwin.spec import Edge, TwinSpec, Variable, spec_from_dict
from causaltwin.validate import experiment_check, holdout, refute


def test_ridge_recovers_coefficients_with_fixed_offsets() -> None:
    rng = np.random.default_rng(0)
    x = rng.normal(size=(2000, 3))
    y = 1.0 + x @ np.array([2.0, -1.0, 0.5]) + rng.normal(0, 0.1, 2000)
    groups = np.repeat(np.arange(100), 20)
    coef, intercept, se, sigma = fit_linear(x, y, groups, 1e-6)
    np.testing.assert_allclose(coef, [2.0, -1.0, 0.5], atol=0.02)
    assert abs(intercept - 1.0) < 0.02 and abs(sigma - 0.1) < 0.01 and np.all(se > 0)
    coef_fixed, _, se_fixed, _ = fit_linear(x, y, groups, 1e-6, {0: 2.0})
    assert coef_fixed[0] == 2.0 and se_fixed[0] == 0.0
    np.testing.assert_allclose(coef_fixed[1:], [-1.0, 0.5], atol=0.02)


def _graph(edges: list[dict[str, Any]], latent_dynamics: bool = False) -> TwinSpec:
    variables = [
        {"name": "a", "role": "action"},
        {"name": "y", "role": "outcome"},
        {"name": "l", "role": "latent"},
    ]
    return spec_from_dict(
        {"name": "g", "data": "x.csv", "time": "t", "variables": variables, "edges": edges}
    )


def test_confounding_is_read_on_the_time_unrolled_graph() -> None:
    confounded = _graph(
        [
            {"source": "a", "target": "y"},
            {"source": "l", "target": "y"},
            {"source": "l", "target": "a"},
        ]
    )
    assert confounded_parents(confounded, "y") == {("a", 0): ["l"]}
    iid = _graph(
        [
            {"source": "a", "target": "y"},
            {"source": "y", "target": "y", "lag": 1},
            {"source": "l", "target": "y"},
        ]
    )
    assert confounded_parents(iid, "y") == {}  # an i.i.d. latent does not reach y[t-1]
    persistent = _graph(
        [
            {"source": "a", "target": "y"},
            {"source": "y", "target": "y", "lag": 1},
            {"source": "l", "target": "y"},
            {"source": "l", "target": "l", "lag": 1},
        ]
    )
    assert confounded_parents(persistent, "y") == {("y", 1): ["l"]}


def test_retail_experiment_corrects_the_confounded_promotion(retail_twin: CausalTwin) -> None:
    ident = {i.source: i for i in retail_twin.identification}
    promo, price = ident["promo"], ident["price"]
    assert promo.label == "experiment" and promo.confounders == ["shock"]
    assert promo.observational > 9.5  # biased upward by the latent shock
    assert abs(promo.estimate - 8.0) < 1.5
    assert price.label == "adjustment" and abs(price.estimate + 2.5) < 0.4
    lag = retail_twin.equations["demand"]
    assert abs(lag.coef[lag.index("demand", 1)] - 0.45) < 0.05


def test_factual_replay_is_exact_and_counterfactual_follows_the_truth(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    panel = retail_prepared.panel
    start, stop = 60, 67
    factual, cf = retail_twin.counterfactual(panel, {}, start, stop)
    obs = panel.values["demand"][:, start:stop]
    np.testing.assert_allclose(factual["demand"][:, start:stop], obs, atol=1e-8)
    np.testing.assert_allclose(cf["demand"][:, start:stop], obs, atol=1e-8)
    # promotion on day `start` only: effect decays with the demand memory
    plan = panel.values["promo"].copy()
    plan[:, start] = 1.0
    hit = panel.values["promo"][:, start] == 0
    _, cf = retail_twin.counterfactual(panel, {"promo": plan}, start, stop)
    gain = (cf["demand"] - factual["demand"])[hit, start:stop].sum(axis=1).mean()
    truth = 8.0 * (1 - 0.45**7) / (1 - 0.45)
    assert abs(gain - truth) / truth < 0.15


def test_prior_and_unidentified_edges(retail_prepared: Prepared) -> None:
    spec = retail_prepared.spec
    no_experiment = replace(spec, experiments=())
    twin = CausalTwin.fit(no_experiment, retail_prepared.panel)
    promo = next(i for i in twin.identification if i.source == "promo")
    assert promo.label == "unidentified" and "observational association only" in promo.notes[0]
    edges = tuple(
        replace(e, prior=(5.0, 9.0)) if (e.source, e.target) == ("promo", "demand") else e
        for e in spec.edges
    )
    with_prior = CausalTwin.fit(replace(no_experiment, edges=edges), retail_prepared.panel)
    promo = next(i for i in with_prior.identification if i.source == "promo")
    assert promo.label == "prior" and promo.estimate == pytest.approx(7.0)


def test_churn_adjustment_reverses_the_raw_association(
    churn_prepared: Prepared, churn_twin: CausalTwin
) -> None:
    discount = next(i for i in churn_twin.identification if i.source == "discount")
    assert discount.label == "adjustment" and abs(discount.estimate + 0.9) < 0.35
    v = churn_prepared.panel.values
    raw = np.nanmean(v["churn"][v["discount"] == 1]) - np.nanmean(v["churn"][v["discount"] == 0])
    assert raw > 0  # discounted accounts churn more: confounded by low usage
    effect = churn_twin.effect(churn_prepared.panel, "discount", 1.0, 0.0, "churn", 0, 1)
    assert effect < 0


def test_serialization_round_trip(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    data = json.loads(json.dumps(retail_twin.to_dict()))
    again = CausalTwin.from_dict(retail_prepared.spec, data)
    panel = retail_prepared.panel
    a = retail_twin.effect(panel, "price", 12.0, 8.0, "demand", 30, 40)
    b = again.effect(panel, "price", 12.0, 8.0, "demand", 30, 40)
    assert a == pytest.approx(b)
    assert set(again.behaviour) == {"promo", "price"}


def test_validation_on_the_retail_demo(retail_prepared: Prepared) -> None:
    spec, panel = retail_prepared.spec, retail_prepared.panel
    report = holdout(spec, panel, retail_prepared.experiments)
    assert report["passes"]
    full = retail_prepared.experiments[0]
    used = report["experiments_used"]["test_promo"]
    assert 0 < used < full.n_treated + full.n_control  # only rows before the cutoff
    assert report["targets"]["demand"]["skill_vs_best_reference"] > 0.2
    refutations = {r["edge"]: r for r in refute(spec, panel, repeats=2)}
    assert all(r["placebo_passes"] for r in refutations.values())
    check = experiment_check(spec, panel, retail_prepared.experiments)
    assert check[0]["confounding_flag"] and check[0]["z"] > 2


def test_categorical_parents_and_binary_targets() -> None:
    rng = np.random.default_rng(1)
    E = 2000
    seg = rng.integers(0, 3, size=E).astype(float)
    a = (rng.uniform(size=E) < 0.5).astype(float)
    logit = -0.5 + 1.2 * a + np.array([0.0, 0.8, -0.8])[seg.astype(int)]
    y = (rng.uniform(size=E) < 1 / (1 + np.exp(-logit))).astype(float)
    spec = TwinSpec(
        "c",
        "x.csv",
        (
            Variable("seg", "covariate", "categorical"),
            Variable("a", "action", "binary"),
            Variable("y", "outcome", "binary"),
        ),
        edges=(Edge("seg", "y"), Edge("a", "y")),
    )
    panel = Panel(
        tuple(map(str, range(E))),
        (0,),
        "index",
        {"seg": seg[:, None], "a": a[:, None], "y": y[:, None]},
        {"seg": ("0", "1", "2")},
    )
    twin = CausalTwin.fit(spec, panel)
    eq = twin.equations["y"]
    assert [f.label for f in eq.features] == ["seg==1", "seg==2", "a"]
    assert abs(eq.coef[2] - 1.2) < 0.25
    noise = twin.abduct(panel, np.random.default_rng(0))
    replay = twin.simulate(panel.copy_values(), noise, 0, 1, np.random.default_rng(0))
    np.testing.assert_array_equal(replay["y"], y[:, None])  # abducted uniforms reproduce y
