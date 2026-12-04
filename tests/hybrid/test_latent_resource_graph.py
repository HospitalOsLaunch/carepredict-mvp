"""Checks for the opt-in synthetic resource graph and its paired comparison."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
import torch

from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.resource_graph import VERSION, ResourceGraph, encode, stack
from hospitalos.latent_world.scenario_contract import CleaningPriority, ScenarioRequest
from hospitalos.latent_world.scenarios import heads
from scripts.evaluate_latent_resource_graph import Arm, ordered, prefix, short
from scripts.latent_pretraining import dump
from scripts.latent_resource_graph_fit import Example, batch, examples, restore, save, train
from scripts.latent_resource_training_data import (
    DEV,
    SELECT,
    TRAIN,
    Calendar,
    Job,
    outcomes,
    plans,
    read,
    request,
)


def active_net(masked: bool = False) -> ResourceGraph:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(41)
        net = ResourceGraph(GraphWorld(), topology_only=masked)
        out = net.reply[-1]
        assert isinstance(out, torch.nn.Linear)
        torch.nn.init.normal_(out.weight, std=0.05)
    return net


def test_zero_messages_then_permutation_and_padding() -> None:
    x = encode(request(9100))
    zero = ResourceGraph(GraphWorld())
    torch.testing.assert_close(zero(x)[0], zero.base(*x[:6], tuple(range(1, 32, 2))))
    net = active_net()
    a, b = net(x)
    # Reverse both vertex sets, including the cleaning pool.
    permuted = x._replace(
        history=x.history.flip(2),
        static=x.static.flip(1),
        graph=x.graph.flip(1, 2),
        inherited=x.inherited.flip(2),
        moves=x.moves.flip(2),
        resources=x.resources.flip(2),
        edges=x.edges.flip(2, 3),
    )
    c, d = net(permuted)
    torch.testing.assert_close(a.flip(2), c)
    torch.testing.assert_close(b, d)
    c, d = net(stack([x, encode(request(9103))]))
    torch.testing.assert_close(a[0], c[0])
    torch.testing.assert_close(b[0], d[0])


def test_observed_conditions_and_matched_mask() -> None:
    req = request(9100)
    x = encode(req)
    # Forecast inputs are independent of the simulated future and Monte Carlo budget.
    y = encode(req.model_copy(update={"seed": 35, "samples": 8}))
    for a, b in zip(x, y, strict=True):
        assert torch.equal(a, b)
    raw = req.model_dump()
    at = req.origin.at
    data = raw["resource_learning"]
    data["waiting"] = []
    data["streams"][0]["suspensions"] = [
        {"start_at": at, "end_at": at + timedelta(minutes=22.5), "available_at": at}
    ]
    y = encode(ScenarioRequest.model_validate(raw))
    assert x.resources[..., 12].sum() > 0 and y.resources[..., 12].sum() == 0
    assert x.resources[0, 0, :, 14].sum() > 0 and y.resources[0, 0, :, 14].sum() == 0
    torch.testing.assert_close(y.resources[0, 1, :, 14], x.resources[0, 1, :, 14] / 2)
    masked = active_net(True)
    for a, b in zip(masked(x), masked(y), strict=True):
        assert torch.equal(a, b)
    net = active_net()
    for a, b in zip(net(x), net(y), strict=True):
        assert not torch.equal(a, b)


def test_timed_priority_and_inherited_cleaning() -> None:
    req = request(9100)
    raw = req.model_dump()
    at = req.origin.at
    raw["bed_turnover"]["confirmed_priority"] = {
        "unit_id": "U0",
        "start_at": at,
        "end_at": at + timedelta(minutes=45),
        "available_at": at,
    }
    req = ScenarioRequest.model_validate(raw)
    x = encode(
        req, priority="U0", cleaning=CleaningPriority(unit_id="U1", start_min=7.5, end_min=30)
    )
    assert x.edges[0, :4, :, -1, 1].tolist() == [[0.5, 0.5], [0, 1], [1, 0], [0, 0]]
    assert not x.edges[0, :4, :, :-1, 1].any()
    assert x.edges[0, 4, 0, :-1, 1].all()
    assert not x.edges[0, :, 1, :-1, 1].any()


def test_reject_lost_joint_compatibility_and_unknown_inputs() -> None:
    req = request(9103)
    raw = req.model_dump()
    raw["departure_bookings"][0]["transport_at"]["compatible"] = ["T0"]
    with pytest.raises(ValueError, match="joint compatibility"):
        encode(ScenarioRequest.model_validate(raw))
    raw = req.model_dump()
    raw["resource_learning"]["streams"][0]["smr"] = ["B0"]
    with pytest.raises(ValueError, match="external transport"):
        encode(ScenarioRequest.model_validate(raw))
    with pytest.raises(ValueError, match="Unknown dispatch"):
        encode(req, priority="U9")
    with pytest.raises(ValueError, match="synchronized"):
        encode(req.model_copy(update={"resource_learning": None}))


def test_oracle_respects_joint_release_priority_and_left_limit() -> None:
    jobs = (Job("a", "U0", 0, 30, 60), Job("b", "U1", 0, 30, 60))
    clock = Calendar((0.0,), (30.0,), jobs)
    exits, risk = clock.dispatch(None)
    assert exits == {"a": 0.5, "b": 1.5}
    assert clock.dispatch("U1")[0] == {"b": 0.5, "a": 1.5}
    assert risk[:4].tolist() == [[0, 1], [1, 1], [0, 1], [1, 1]]
    external = Job("@", None, 0, 45, 0)
    assert Calendar((0.0,), (30.0,), (*jobs, external)).dispatch("U0")[0]["a"] == 0.75


def test_training_and_artifact_pairing(tmp_path: Path) -> None:
    assert not (set(TRAIN) & set(SELECT) or set(DEV) & (set(TRAIN) | set(SELECT)))
    with pytest.raises(ValueError, match="Diagnostic"):
        examples(tmp_path, DEV)
    req = request(9100)
    menu = plans(req)[:3]
    paths, risk = outcomes(req, 9100, 0, 2, menu)
    data = batch([Example(req, p, paths[:, i], risk[:, i], 0) for i, p in enumerate(menu)])
    with torch.random.fork_rng(devices=[]):
        base = GraphWorld()
        state = {k: v.clone() for k, v in base.state_dict().items()}
        net, step, value = train(base, data, data, 409, False, steps=2)
    assert step == 2 and np.isfinite(value)
    assert all(torch.equal(v, state[k]) for k, v in base.state_dict().items())
    assert all(p.grad is None for p in base.parameters())
    out = net.reply[-1]
    assert isinstance(out, torch.nn.Linear) and torch.count_nonzero(out.weight)
    path = tmp_path / "resources-409.pt"
    digest = save(
        path,
        {
            "base": state,
            "adapter": {k: v for k, v in net.state_dict().items() if not k.startswith("base.")},
            "heads": dump(heads()).decode(),
            "topology_only": False,
        },
    )
    (tmp_path / "manifest.json").write_bytes(
        dump({"method": VERSION, "sha256": {"resources-409": digest}})
    )
    model, w, restored = restore(tmp_path, "resources-409")
    assert restored and restored.base is model and restored.matches(w)
    torch.testing.assert_close(restored(data.x), net(data.x))
    with pytest.raises(ValueError, match="already bound"):
        restored.bind(w)
    with pytest.raises(ValueError, match="paired model"):
        Arm(model, {**w, "noise": w["noise"] + 1}, restored).replay(req)
    with pytest.raises(ValueError, match="paired model"):
        Arm(GraphWorld(), w, restored).replay(req)
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValueError, match="fingerprint"):
        restore(tmp_path, "resources-409")
    np.savez(tmp_path / "9100-0.npz", paths=paths, risk=risk, key="stale")
    with pytest.raises(ValueError, match="Stale"):
        read(tmp_path, 9100, 0, req)


def test_no_phantom_priority_and_unchanged_allocator() -> None:
    req = request(9300)
    raw = req.model_dump()
    raw["samples"] = 8
    raw["resource_learning"]["active"] = []
    raw["bed_turnover"]["teams"] = 16
    raw["bed_turnover"]["jobs"] = []
    for a in raw["shared_resources"]["assets"]:
        a["blocks"] = [
            {
                "start_at": req.origin.at,
                "end_at": req.origin.at + timedelta(hours=9),
                "reason": "confirmed",
            }
        ]
    req = ScenarioRequest.model_validate(raw)
    net = active_net()
    net.bind(heads())
    arm = Arm(net.base, heads(), net)
    long = arm.replay(req)
    prefix(req, arm.replay(short(req)), long)
    assert long["recommendation_status"] == "comparison_only"
    diagnostics = long["experimental_resource_graph"]["plans"]
    assert set(diagnostics) == {p.name for p in plans(req)}
    assert diagnostics["no_op"] != diagnostics["auto-dispatch-0"]
    rows = ordered(req, long)
    for r in rows[1:3]:
        assert r["mean"] == rows[0]["mean"] and r["examples"] == rows[0]["examples"]
    by_name = {r["id"]: r for r in rows}
    assert by_name["nurse"]["mean"] == by_name["combined"]["mean"]
    ordinary = Arm(net.base, heads()).replay(req)
    assert "experimental_resource_graph" not in ordinary
    for x, y in zip(rows, ordered(req, ordinary), strict=True):
        assert x["dispatch"] == y["dispatch"] and x["stay_overrides"] == y["stay_overrides"]


def test_reliability_includes_endpoints_and_weights_sites() -> None:
    from scripts.diagnose_resource_replay import reliability

    p = np.array([0.0, 0.04, 1.0])
    freq = np.array([0.1, 0.14, 0.8])
    weights = np.array([0.5, 0.5, 1.0])
    result = reliability(p, freq, weights)
    assert [r["bin"] for r in result["bins"]] == [0, 9]
    assert result["mean_absolute_bin_gap"] == pytest.approx(0.15)
    with pytest.raises(ValueError):
        reliability(p, freq + 1, weights)


def test_adapter_owns_frozen_snapshot_and_rejects_unbound_intervals() -> None:
    from hospitalos.latent_world.scenarios import explore

    base = GraphWorld().train()
    param = next(base.parameters())
    original = param.detach().clone()
    net = ResourceGraph(base).eval()
    assert base.training and param.requires_grad
    assert not any(p.requires_grad for p in net.base.parameters())
    with torch.no_grad():
        param.add_(1)
    torch.testing.assert_close(next(net.base.parameters()), original)
    req = request(9300).model_copy(update={"samples": 8, "flow_readout": "full_state"})
    weights = heads()
    net.bind(weights)
    errors = [np.zeros((req.steps, len(req.origin.wards), 3)) for _ in range(16)]
    with pytest.raises(ValueError, match="external residuals"):
        explore(req, net.base, 0, weights, resource_graph=net, residuals=errors)
    result = explore(req, net.base, 0, weights, resource_graph=net)
    assert result["interval_source"] == "scenario_draws"
    assert not any(result["plans"][0]["calibration_origins_by_lead"])
