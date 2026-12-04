"""The extended menu must preserve paired futures, constraints and nonlinear effects."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import product

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.regime import SCALES
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    available_staff,
    common_tape,
    heads,
    simulate,
    wait_by_unit,
)
from scripts.evaluate_latent_resource_graph import short
from scripts.intrashift_mixture import Mixture
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime import Models
from scripts.latent_residual_fit import Bundle
from scripts.latent_resource_training_data import plans
from scripts.selection_data import observed, probe
from scripts.shift14_plans import actions, menu, simulate_menu


@pytest.fixture(scope="module")
def req() -> ScenarioRequest:
    # A previous training fixture includes a dated nursing commitment. The new
    # proposal sends staff back across that same edge during its first two hours.
    return probe(13100, 4, observed(13100, 0)[:4]).model_copy(update={"samples": 8})


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(514)
        linear = Residual("linear")
        torch.nn.init.normal_(linear.out.weight, std=0.2)
        return Models(
            Bundle(GraphWorld(), heads(), {"linear": linear}, datetime(2026, 9, 1, tzinfo=UTC)),
            "fixture",
        )


@pytest.fixture(scope="module")
def forecasts(req: ScenarioRequest, models: Models) -> dict[str, Array]:
    before = req.model_dump_json()
    result = simulate_menu(req, models)
    assert req.model_dump_json() == before
    return result


def test_cartesian_product_preserves_prefix_and_dated_staffing(req: ScenarioRequest) -> None:
    legacy = plans(req)
    combined = menu(req)
    names = actions(req)
    assert combined[: len(legacy)] == legacy
    assert list(names) == [p.name for p in combined]
    assert names["no_op"] == []
    assert Counter(map(len, names.values())) == {0: 1, 1: 7, 2: 15, 3: 9}
    by_name = {p.name: p for p in legacy}
    assert len({tuple(v) for v in names.values()}) == 32
    controls = {
        (p.priority, p.cleaning.unit_id if p.cleaning else None, bool(p.moves)) for p in combined
    }
    units = [None, "U0", "U1", "U2"]
    assert controls == set(product(units, units, (False, True)))
    assert req.origin.decision_commitments(480)
    baseline = available_staff(req, ())
    for p in combined:
        singles = [by_name[k] for k in names[p.name]]
        assert [s.priority for s in singles if s.priority] == ([p.priority] if p.priority else [])
        assert [s.cleaning for s in singles if s.cleaning] == ([p.cleaning] if p.cleaning else [])
        assert [s.moves for s in singles if s.moves] == ([p.moves] if p.moves else [])
        req.check_plan(p.moves)
        staff = available_staff(req, p.moves)
        np.testing.assert_allclose(staff.sum(1), baseline.sum(1))
        if p.moves:
            np.testing.assert_array_equal(staff[6:], baseline[6:])


def test_no_unproposed_actions_and_no_two_staffing_policies_at_once(req: ScenarioRequest) -> None:
    inv = req.shared_resources
    assert inv
    no_priority = inv.model_copy(update={"compare_priorities": ()})
    no_proposals = req.model_copy(update={"shared_resources": no_priority, "plans": ()})
    assert actions(no_proposals) == {"no_op": []}
    no_loan = req.model_copy(update={"plans": req.plans[:-1]})
    assert len(menu(no_loan)) == 16 and all(not p.moves for p in menu(no_loan))
    nurse = req.plans[-1]
    reduced = nurse.model_copy(
        update={"id": "half", "moves": (nurse.moves[0].model_copy(update={"fte": 0.5}),)}
    )
    extra = req.model_copy(update={"plans": (*req.plans, reduced)})
    expanded = actions(extra)
    assert len(expanded) == 48
    assert all(not {"nurse", "half"}.issubset(parts) for parts in expanded.values())


def test_refuse_unsupported_or_invalid_schedules_even_after_unvalidated_copy(
    req: ScenarioRequest,
) -> None:
    nurse = req.plans[-1]
    invalid = nurse.model_copy(update={"moves": (nurse.moves[0].model_copy(update={"fte": 100}),)})
    with pytest.raises(ValueError):
        menu(req.model_copy(update={"plans": (invalid,)}))
    mixed = nurse.model_copy(update={"cleaning_priority": req.plans[0].cleaning_priority})
    misaligned = nurse.model_copy(update={"reference_at": req.origin.at - timedelta(minutes=30)})
    for p in (mixed, misaligned):
        with pytest.raises(ValueError, match="single synchronized"):
            actions(req.model_copy(update={"plans": (p,)}))


def test_all_single_draws_match_previous_engine_and_every_plan_shares_inflows(
    req: ScenarioRequest,
    models: Models,
    forecasts: dict[str, Array],
) -> None:
    legacy = Mixture(req, models)
    n = len(plans(req))
    assert forecasts["means"].shape == (7, 32, 16, 3, 8)
    for h in ("H4", "H8"):
        assert forecasts[h].shape == (7, 8, 32, 3)
    for i, scale in enumerate(SCALES):
        old = legacy._component("linear", scale)
        np.testing.assert_array_equal(forecasts["means"][i, :n], old.means)
        for h in ("H4", "H8"):
            np.testing.assert_array_equal(forecasts[h][i, :, :n], old.waits[h])
        for j, path in enumerate(forecasts["means"][i]):
            np.testing.assert_array_equal(path[..., 3], forecasts["means"][0, 0, ..., 3])
            check_conservation(req, path)
            for h, end in (("H4", 8), ("H8", 16)):
                np.testing.assert_allclose(
                    wait_by_unit(req, path[:end]), forecasts[h][i, :, j].mean(0)
                )


def test_joint_draws_match_independent_horizon_calls_and_include_interactions(
    req: ScenarioRequest,
    models: Models,
    forecasts: dict[str, Array],
) -> None:
    combined = menu(req)
    parts = actions(req)
    indices = {p.name: i for i, p in enumerate(combined)}
    p = combined[-1]
    assert p.priority and p.cleaning and p.moves
    for h, r in (("H4", short(req)), ("H8", req)):
        r = r.model_copy(update={"flow_readout": "no_latent"})
        for i in (0, len(SCALES) - 1):
            policy = models.policy(r, "linear", SCALES[i], "parity") if i else models.physical()
            tape = common_tape(r, policy.weights)
            allocation = tape.census.dispatch(r, (), p.priority)
            path = simulate(
                r,
                policy.base,
                p.moves,
                policy.weights,
                tape,
                p.cleaning,
                allocation=allocation,
                correction=policy.correction,
            )
            check_conservation(r, path)
            np.testing.assert_array_equal(forecasts[h][i, :, -1], wait_by_unit(r, path))
            np.testing.assert_array_equal(forecasts["means"][i, -1, : r.steps], path.mean(1))
        # At least one joint outcome must disagree with adding the corresponding
        # single effects. This catches a shortcut that drops cross-unit feedback.
        changes = forecasts[h] - forecasts[h][:, :, :1]
        assert any(
            np.any(changes[:, :, i] != changes[:, :, [indices[k] for k in parts[p.name]]].sum(2))
            for i, p in enumerate(combined)
            if len(parts[p.name]) > 1
        )
