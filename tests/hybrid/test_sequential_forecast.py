"""Main-engine mechanics on the source-generated public synthetic test fixture."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import numpy as np
import pytest
import torch

from hospitalos.latent_world.contract import Commitment, Move, Origin
from hospitalos.latent_world.scenarios import common_tape, heads
from scripts import sequential_forecast as adapter
from scripts.latent_bed_turnover_benchmark import graph
from scripts.sequential_data import SequentialWorld


@pytest.fixture
def predictor() -> adapter.MainPredictor:
    # hybrid-mvp prepares this local public fixture from source before running tests.
    return adapter.MainPredictor(graph(), heads())


def test_public_origin_only_and_declared_stay_age_proxy(predictor: adapter.MainPredictor) -> None:
    ordinary = SequentialWorld(30500, nodes=3)
    reversed_effect = SequentialWorld(30500, nodes=3, mechanism="reversed")
    assert ordinary.origin == reversed_effect.origin
    origin = ordinary.origin
    req = adapter.request(origin, samples=8, seed=51)
    assert req.origin.hospital_id == origin.hospital_id and req.origin.at == origin.at
    assert req.origin.history == origin.history and set(req.origin.edges) == set(origin.edges)
    assert len(req.stays) == sum(r.occupied for r in origin.history[-1].wards.values())
    assert all(
        timedelta(hours=4) <= origin.observed_at - stay.admitted_at <= timedelta(hours=8)
        for stay in req.stays
    )
    assert all(stay.available_at == origin.at for stay in req.stays)
    assert all(b.issued_at <= origin.at for b in req.context.values())
    assert not req.generate_plans and req.horizon_hours == 4
    options = adapter.staffing_menu(origin, maximum=3)
    # The forecast cannot advance the independent environment or read future labels.
    with patch.object(SequentialWorld, "_advance_quarter", side_effect=AssertionError("oracle")):
        a = predictor.forecast(origin, options, samples=8, seed=51)
        b = predictor.forecast(reversed_effect.origin, options, samples=8, seed=51)
    np.testing.assert_array_equal(a.costs, b.costs)


def test_menu_respects_inherited_loans_and_preserves_noop_reference() -> None:
    origin = SequentialWorld(30501, nodes=3).origin
    edge = origin.edges[0]
    roster = next(w.nurses for w in origin.wards if w.id == edge.source)
    # Leave less than the smallest new loan in the donor unit.
    amounts = [1.0] * int(roster)
    remainder = roster - int(roster)
    if remainder:
        amounts.append(remainder)
    committed = tuple(
        Commitment(
            source=edge.source,
            target=edge.target,
            start_min=0.0,
            end_min=120.0,
            fte=amount,
            commitment_id=f"existing-{i}",
            available_at=origin.at,
            reference_at=origin.at,
        )
        for i, amount in enumerate(amounts)
    )
    occupied = Origin.model_validate({**origin.model_dump(), "commitments": committed})
    before = occupied.model_dump(mode="json")
    options = adapter.staffing_menu(occupied, maximum=40)
    assert options[0] == () and len(set(options)) == len(options)
    assert all(not action or action[0].source != edge.source for action in options)
    for action in options:
        occupied.check_moves(occupied.decision_commitments(480.0) + action)
    req = adapter.request(occupied, samples=8, seed=11)
    assert req.origin.commitments == occupied.commitments
    assert occupied.model_dump(mode="json") == before


def test_one_common_tape_preserves_action_pairing_and_option_permutation(
    predictor: adapter.MainPredictor,
) -> None:
    origin = SequentialWorld(30502, nodes=3).origin
    options = adapter.staffing_menu(origin, maximum=3)
    with patch.object(adapter, "common_tape", wraps=common_tape) as tape:
        first = predictor.forecast(origin, options, samples=8, seed=72)
        assert tape.call_count == 1
    repeated = predictor.forecast(origin, options, samples=8, seed=72)
    permuted = predictor.forecast(origin, ((), options[2], options[1]), samples=8, seed=72)
    np.testing.assert_array_equal(first.costs, repeated.costs)
    np.testing.assert_array_equal(first.costs, permuted.costs[[0, 2, 1]])
    assert first.costs.shape == (3, 8, 3)
    assert np.isfinite(first.costs).all() and (first.costs >= 0).all()
    assert first.success_probability + first.loss_probability <= 1
    with pytest.raises(ValueError, match="first option"):
        predictor.forecast(origin, (options[1],), samples=8, seed=72)


def test_cost_columns_remain_aligned_with_the_supplied_public_origin(
    predictor: adapter.MainPredictor,
) -> None:
    origin = SequentialWorld(30503, nodes=3).origin
    swapped = Origin.model_validate({**origin.model_dump(), "wards": tuple(reversed(origin.wards))})
    options = adapter.staffing_menu(origin, maximum=2)
    a = predictor.forecast(origin, options, samples=8, seed=17)
    b = predictor.forecast(swapped, options, samples=8, seed=17)
    np.testing.assert_array_equal(a.costs, b.costs[..., ::-1])


def test_no_latent_prediction_does_not_depend_on_graph_parameters() -> None:
    first = deepcopy(graph())
    second = deepcopy(first)
    with torch.no_grad():
        for parameter in second.parameters():
            parameter.add_(3)
    a = adapter.MainPredictor(first, heads(), readout="no_latent")
    b = adapter.MainPredictor(second, heads(), readout="no_latent")
    origin = SequentialWorld(30504, nodes=3).origin
    options = adapter.staffing_menu(origin, maximum=2)
    np.testing.assert_array_equal(
        a.forecast(origin, options, samples=8, seed=85).costs,
        b.forecast(origin, options, samples=8, seed=85).costs,
    )


def test_selected_success_excludes_local_losses_even_when_total_wait_improves(
    predictor: adapter.MainPredictor,
) -> None:
    origin = SequentialWorld(30505, nodes=3).origin
    options = adapter.staffing_menu(origin, maximum=2)
    base = np.full((8, 3), 100.0)
    option = base.copy()
    option[:4] += np.array([70.0, -90.0, 0.0])  # Total improvement with a large local loss.
    option[4:7] -= np.array([10.0, 0.0, 0.0])  # Three successful, non-harmful draws.
    option[7] += np.array([5.0, 0.0, 0.0])  # No success and no large local loss.
    # Only the cost reduction is controlled; the model and physical paths are real.
    with patch.object(adapter, "wait_by_unit", side_effect=(base, option)):
        result = predictor.forecast(origin, options, samples=8, seed=29)
    assert result.gain > 0
    assert result.loss_probability == 0.5
    assert result.success_probability == 3 / 8
    assert not result.eligible


def test_actual_wait_cost_uses_the_same_trapezoid_as_the_main_engine() -> None:
    origin = SequentialWorld(30506, nodes=3).origin
    path = np.zeros((2, 3, 3))
    path[:, :, 0] = [[2, 4, 6], [1, 0, 3]]
    initial = np.asarray([origin.history[-1].wards[w.id].waiting for w in origin.wards])
    expected = np.trapezoid(np.vstack((initial, path[..., 0])), dx=30, axis=0)
    np.testing.assert_array_equal(adapter.wait_cost(origin, path), expected)
    with pytest.raises(ValueError):
        adapter.wait_cost(origin, np.zeros((0, 3, 3)))
    malformed = path.copy()
    malformed[0, 0, 0] = np.nan
    with pytest.raises(ValueError):
        adapter.wait_cost(origin, malformed)


def test_model_fingerprint_covers_configuration_and_isolates_constructor_inputs() -> None:
    original = deepcopy(graph())
    altered = deepcopy(original)
    altered.actions = False
    assert adapter.graph_hash(original) != adapter.graph_hash(altered)
    weights = deepcopy(heads())
    predictor = adapter.MainPredictor(original, weights)
    frozen_hash = predictor.model_hash
    weights["noise"] += 1
    original.actions = False
    origin = SequentialWorld(30507, nodes=3).origin
    predictor.forecast(origin, ((),), samples=8, seed=31)
    assert predictor.model_hash == frozen_hash
    assert predictor.net.actions
    assert predictor.weights["noise"] != weights["noise"]
    predictor.net.actions = False
    with pytest.raises(ValueError):
        predictor.forecast(origin, ((),), samples=8, seed=31)


def test_invalid_proposal_cannot_bypass_inherited_staffing(
    predictor: adapter.MainPredictor,
) -> None:
    origin = SequentialWorld(30508, nodes=3).origin
    move = adapter.staffing_menu(origin, maximum=2)[1][0]
    oversized = tuple(Move(**{**move.model_dump(), "fte": 1.0}) for _ in range(10))
    with pytest.raises(ValueError):
        predictor.forecast(origin, ((), oversized), samples=8, seed=31)
