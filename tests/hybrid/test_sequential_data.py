"""Physical histories and counterfactual integrity for the new development corpus."""

from dataclasses import replace

import numpy as np
import pytest
import torch

from hospitalos.latent_world.contract import Move, path_tensors
from hospitalos.latent_world.learning import BOUNDS
from scripts.sequential_data import SequentialWorld, generate_corpus, observed, validate_partitions


def test_realized_history_and_h4_branch_have_identical_prefix() -> None:
    world = SequentialWorld(30000, nodes=3)
    before = world.origin
    action = world.admissible_actions()[2]
    factual = world.rollout(action)
    assert world.origin == before
    next_origin = world.step(action)
    np.testing.assert_array_equal(observed(next_origin), factual[0])
    assert next_origin.history[:-1] == before.history[1:]
    assert any(r.staffing_delta != 0 for r in next_origin.history[-1].wards.values())
    assert len(next_origin.commitments) == 1
    assert np.all(world.conservation_error == 0)
    x, bounds = path_tensors(next_origin, (), tuple(float(t) for t in range(30, 241, 30)))
    assert bounds == BOUNDS
    assert torch.count_nonzero(x[0][..., 4]) > 0
    assert torch.count_nonzero(x[3]) > 0
    assert torch.count_nonzero(x[4]) == 0


def test_noop_preserves_commitments_and_forks_do_not_change_past() -> None:
    world = SequentialWorld(30001)
    world.step(world.admissible_actions()[2])
    commitment = world.origin.commitments[0]
    same = world.clone()
    fresh = world.clone(stream=73)
    assert same.origin == fresh.origin == world.origin
    a = world.step(())
    assert a.commitments == (commitment,)
    assert a == same.step(())
    fresh.step(())
    assert world.prior_actions == fresh.prior_actions == 1
    np.testing.assert_array_equal(world.conservation_error, 0)
    assert not np.array_equal(world.rollout(()), fresh.rollout(()))


def test_feasible_actions_conserve_patients_and_effective_staffing() -> None:
    world = SequentialWorld(30002, mechanism="reversed", pressure="surge", nodes=3)
    for tick in range(16):
        options = world.admissible_actions()
        origin = world.step(options[(3 * tick + 1) % len(options)])
        assert len({c.commitment_id for c in origin.commitments}) == len(origin.commitments)
        assert np.all(world.conservation_error == 0)
        for ward in origin.wards:
            reading = origin.history[-1].wards[ward.id]
            assert 0 <= reading.occupied <= ward.beds
            assert reading.waiting >= 0 and reading.nursing_backlog_minutes >= 0
            assert ward.nurses + reading.staffing_delta >= -1e-9


def test_infeasible_moves_are_rejected_without_mutating_the_world() -> None:
    world = SequentialWorld(30003)
    before = world.origin
    move = world.admissible_actions()[1][0]
    bad = tuple(Move(**{**move.model_dump(), "fte": 1.0}) for _ in range(10))
    with pytest.raises(ValueError, match="roster"):
        world.step(bad)
    assert world.origin == before
    off_grid = Move(**{**move.model_dump(), "start_min": 7.0})
    with pytest.raises(ValueError, match="quarter-hour"):
        world.step((off_grid,))
    assert world.origin == before


def test_scheduled_action_cannot_change_earlier_observations() -> None:
    world = SequentialWorld(30007)
    move = world.admissible_actions()[2][0]
    later = Move(**{**move.model_dump(), "start_min": 60.0})
    np.testing.assert_array_equal(world.rollout((later,))[:2], world.rollout(())[:2])
    exported = world.origin
    exported.history[-1].wards.pop("U0")
    assert "U0" in world.origin.history[-1].wards


def test_matched_corpus_sizes_actual_exposure_and_reproducibility() -> None:
    natural = generate_corpus((30004,), nodes=3, decisions=3, mode="natural")
    paired = generate_corpus((30004,), nodes=3, decisions=3, mode="paired")
    active = generate_corpus((30004,), nodes=3, decisions=3, mode="interventional")
    repeat = generate_corpus((30004,), nodes=3, decisions=3, mode="interventional")
    assert len(natural) == len(paired) == len(active) == 3
    assert paired[0].origin == active[0].origin == natural[0].origin
    assert paired[0].action == active[0].action
    assert active[1].prior_actions == 1 and paired[1].prior_actions == 0
    assert active[0].next_origin == active[1].origin
    assert paired[0].next_origin == paired[1].origin
    assert all(not row.executed_action for row in paired)
    for row, same in zip(active, repeat, strict=True):
        np.testing.assert_array_equal(row.factual, same.factual)
        np.testing.assert_array_equal(row.control, same.control)
        assert not row.factual.flags.writeable
        assert set(row.origin.model_dump()) == set(natural[0].origin.model_dump())
    for row in natural:
        np.testing.assert_array_equal(row.factual, row.control)


def test_partition_and_branch_integrity_are_enforced() -> None:
    train = generate_corpus((30005,), split="train", decisions=1)
    validate_partitions(train)
    with pytest.raises(ValueError, match="site"):
        validate_partitions(train, (replace(train[0], split="qualification"),))
    other = generate_corpus((30105,), split="qualification", decisions=1)
    validate_partitions(train, other)
    with pytest.raises(ValueError, match="mechanism"):
        validate_partitions(train, other, separate_mechanisms=True)
    future = train[0].factual.copy()
    future[0, 0, 0] += 1
    with pytest.raises(ValueError, match="executed branch"):
        replace(train[0], factual=future)


def test_neutral_mechanism_has_no_effect_but_records_real_exposure() -> None:
    world = SequentialWorld(30006, mechanism="neutral")
    action = world.admissible_actions()[2]
    np.testing.assert_array_equal(world.rollout(action), world.rollout(()))
    after = world.step(action)
    assert any(r.staffing_delta != 0 for r in after.history[-1].wards.values())
