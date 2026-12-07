"""Sequential training crosses real decision prefixes without changing production weights."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import torch

from hospitalos.latent_world.learning import encode_blob
from hospitalos.latent_world.model import GraphWorld
from scripts.latent_pretraining import objective
from scripts.sequential_data import SequentialTransition, generate_corpus
from scripts.sequential_pretraining import (
    ARMS,
    BudgetExceeded,
    Protocol,
    batch_objective,
    build,
    corpus_digest,
    evaluate,
    fit_arms,
    load_graph,
    prepare_corpus,
    reencoded_predictions,
)


@pytest.fixture(scope="module")
def corpora() -> dict[str, tuple[SequentialTransition, ...]]:
    return {
        "natural": generate_corpus((30000,), mode="paired", split="train", decisions=4),
        "interventional": generate_corpus((30000,), split="train", decisions=4),
        "selection": generate_corpus((30100,), split="select", decisions=4),
        "test": generate_corpus((30300,), split="test", decisions=4),
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"select_sites": (30000,)},
        {"evaluate_sites": ()},
        {"train_sites": (8100,)},
        {"updates": True},
        {"decisions": 1},
        {"max_seconds": float("nan")},
        {"sequence_weight": float("inf")},
    ],
)
def test_invalid_or_overlapping_research_protocol(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Protocol(**kwargs)


def test_future_targets_and_hidden_mechanisms_never_enter_inputs(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    rows = corpora["interventional"]
    target = rows[0].factual.copy()
    target[1:, :, 0] += 19.0
    changed = (replace(rows[0], factual=target, mechanism_family="neutral"), *rows[1:])
    original, alternate = prepare_corpus(rows), prepare_corpus(changed)
    for a, b in zip(original.pairs.x, alternate.pairs.x, strict=True):
        torch.testing.assert_close(a, b, rtol=0, atol=0)
    assert corpus_digest(rows) != corpus_digest(changed)
    assert not torch.equal(original.pairs.factual, alternate.pairs.factual)


def test_causal_links_follow_the_executed_branch_and_cannot_mix_sites(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    natural = prepare_corpus(corpora["natural"])
    interventional = prepare_corpus(corpora["interventional"])
    assert not natural.follow_factual[0]
    assert interventional.follow_factual.all()
    assert torch.count_nonzero(interventional.pairs.x[3][1]) > 0
    assert torch.count_nonzero(natural.pairs.x[3]) == 0
    bad = (
        *corpora["interventional"][:1],
        replace(corpora["interventional"][1], site=30001),
        *corpora["interventional"][2:],
    )
    with pytest.raises(ValueError, match="prefix"):
        prepare_corpus(bad)
    with pytest.raises(ValueError, match="Duplicate"):
        prepare_corpus((*corpora["interventional"], corpora["interventional"][0]))


def test_second_decision_loss_backpropagates_through_first_future_and_reencoding(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    data = prepare_corpus(corpora["interventional"])
    net = GraphWorld()
    first = data.first[:1]
    second = data.second[:1]
    a = data.pairs.factual[first].clone().requires_grad_()
    b = data.pairs.control[first].clone().requires_grad_()
    next_x = tuple(v[second] for v in data.pairs.x)
    c, d = reencoded_predictions(net, a, b, next_x, data.follow_factual[:1])
    loss = objective(c, d, data.pairs.factual[second], data.pairs.control[second], 1.0)
    torch.autograd.backward(loss)
    assert a.grad is not None and torch.count_nonzero(a.grad[:, 0]) > 0
    assert torch.count_nonzero(a.grad[:, 1:]) == 0
    assert b.grad is not None and torch.count_nonzero(b.grad) == 0
    altered = a.detach().clone()
    altered[:, 0, :, 0] += 0.5
    revised, _ = reencoded_predictions(net, altered, b.detach(), next_x, data.follow_factual[:1])
    assert not torch.allclose(c, revised)
    assert any(p.grad is not None and torch.count_nonzero(p.grad) for p in net.encoder.parameters())


def test_zero_sequence_weight_preserves_original_paired_h4_objective(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    data = prepare_corpus(corpora["interventional"])
    net = GraphWorld()
    index = torch.tensor([0, 1])
    unchanged, level, _ = batch_objective(net, data, index, contrast=1, sequence_weight=0)
    augmented, same_level, sequence = batch_objective(
        net, data, index, contrast=1, sequence_weight=1
    )
    torch.testing.assert_close(unchanged, level)
    torch.testing.assert_close(level, same_level)
    torch.testing.assert_close(augmented, level + sequence)
    assert sequence > 0


def test_equal_data_and_coefficients_give_identical_arms_and_budget_is_matched(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    initial = GraphWorld()
    before = {k: v.clone() for k, v in initial.state_dict().items()}
    train = prepare_corpus(corpora["interventional"])
    selection = prepare_corpus(corpora["selection"])
    result = fit_arms(
        Protocol(updates=2, batch_size=2, sequence_weight=0), train, train, selection, initial
    )
    assert result.completed_updates == 2
    assert len(set(result.selected_steps.values())) == 1
    for k, value in result.models[ARMS[0]].state_dict().items():
        assert all(torch.equal(value, result.models[name].state_dict()[k]) for name in ARMS)
    assert all(torch.equal(v, before[k]) for k, v in initial.state_dict().items())
    with pytest.raises(BudgetExceeded):
        fit_arms(Protocol(updates=2), train, train, selection, initial, deadline=0)
    with pytest.raises(ValueError, match="overlap"):
        fit_arms(Protocol(updates=2), train, train, train, initial)


def test_common_panel_keeps_unexecuted_candidates_and_reports_missing_risk_probability(
    corpora: dict[str, tuple[SequentialTransition, ...]],
) -> None:
    panel = prepare_corpus(corpora["test"])
    score = evaluate(GraphWorld(), panel)
    assert score["common_panel"]["all"]["transitions"] == 4
    assert score["two_decision_rollout"]["all"]["transitions"] == 3
    assert score["brier"] is None
    assert np.isfinite(score["common_panel"]["all"]["mae"]).all()
    strata = score["common_panel"]
    assert sum(strata[k]["transitions"] for k in ("prior_0", "prior_1", "prior_2_plus")) == 4


def test_isolated_artifact_tracks_initial_protocol_data_and_rejects_tampering(
    tmp_path: Path,
) -> None:
    initial = tmp_path / "development_initial.pt"
    initial.write_bytes(encode_blob({"weights": GraphWorld().state_dict()}))
    initial_hash = hashlib.sha256(initial.read_bytes()).hexdigest()
    protocol = Protocol(
        train_sites=(30000,),
        select_sites=(30100,),
        evaluate_sites=(30300,),
        decisions=2,
        updates=1,
        batch_size=1,
        max_seconds=60,
    )
    output = tmp_path / "research"
    manifest = build(output, protocol, initial)
    assert manifest["promotion_authorized"] is False
    assert manifest["dependent_readouts_refitted"] is False
    assert manifest["completed_updates_per_arm"] == 1
    assert manifest["initial_checkpoint_sha256"] == initial_hash
    assert hashlib.sha256(initial.read_bytes()).hexdigest() == initial_hash
    assert len(manifest["data_sha256"]) == 4
    assert "scripts/sequential_data.py" in manifest["source_sha256"]
    assert len(manifest["protocol_sha256"]) == len(manifest["code_sha256"]) == 64
    for arm in ARMS:
        assert isinstance(load_graph(output, arm), GraphWorld)
    assert json.loads((output / "results.json").read_bytes())["A_initial"]["brier"] is None
    with pytest.raises(FileExistsError):
        build(output, protocol, initial)
    graph = output / f"{ARMS[0]}.pt"
    graph.write_bytes(graph.read_bytes() + b"bad")
    with pytest.raises(ValueError, match="manifest"):
        load_graph(output, ARMS[0])
