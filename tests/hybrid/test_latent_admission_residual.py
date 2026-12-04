"""Counterexamples for the experimental admission correction."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import torch

from hospitalos.latent_world import admission_residual as ar
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import Array, heads
from scripts.evaluate_latent_resource_graph import ordered, prefix, short
from scripts.latent_pretraining import dump
from scripts.latent_residual_data import DEV, HISTORY, outcomes, request
from scripts.latent_residual_fit import (
    KINDS,
    Bundle,
    Policy,
    adapt,
    batch,
    examples,
    load,
    prediction,
    select_scale,
    train,
)
from scripts.latent_resource_graph_fit import save


def network(kind: ar.Kind) -> ar.Residual:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(41)
        net = ar.Residual(kind)
        torch.nn.init.normal_(net.out.weight, std=0.3)
    return net.eval()


@pytest.mark.parametrize("kind", ["linear", "local", "graph"])
def test_zero_start_causal_peer_messages_and_permutation(kind: ar.Kind) -> None:
    x = torch.randn(3, 8, 2, ar.FEATURES)
    initial = torch.randn(3, 2, 20)
    g = torch.eye(2).flip(0).expand(3, -1, -1)
    assert not ar.Residual(kind)(x, initial, g).any()
    net = network(kind)
    y = net(x, initial, g)
    torch.testing.assert_close(net(x.flip(2), initial.flip(1), g.flip(1, 2)), y.flip(2))
    other = x.clone()
    other[0, 3, 1] += 2
    z = net(other, initial, g)
    assert torch.equal(z[1:], y[1:])
    assert torch.equal(z[0, :3], y[0, :3])
    assert z[0, 3, 0] == y[0, 3, 0]
    assert torch.equal(z[0, :, 0], y[0, :, 0]) == (kind == "local")
    assert torch.equal(net(other, initial, g * 0)[0, :, 0], net(x, initial, g * 0)[0, :, 0])
    assert y.abs().max() <= ar.LIMIT


def test_rollout_inputs_match_training_without_contemporaneous_targets() -> None:
    req = request(DEV.start).model_copy(update={"samples": 8})
    base = GraphWorld()
    net = network("graph")
    c = ar.SiteCorrection(
        base, ar.fingerprint(heads()), req.origin.hospital_id, req.origin.at, "test", net, 1.0
    )
    policy = Policy(base, heads(), c)
    recorded: list[tuple[Array, Array]] = []
    step = ar.Paths.step

    def capture(self: ar.Paths, x: Array) -> Array:
        result = step(self, x)
        recorded.append((x[:3].copy(), result[:3].copy()))
        return result

    with patch.object(ar.Paths, "step", capture):
        replay = policy.replay(req)
    # The first simulated plan is maintenance. Reconstruct the same covariates
    # and network outputs from only the returned completed paths.
    paths = np.asarray(ordered(req, replay)[0]["examples"])[:, None]
    b = batch(req, paths, base, heads(), history=True)
    torch.testing.assert_close(
        b.x, torch.tensor(np.stack([x for x, _ in recorded[:16]], 1), dtype=torch.float32)
    )
    np.testing.assert_allclose(
        prediction(net, b).detach().numpy(), np.stack([d for _, d in recorded[:16]], 1), atol=1e-6
    )
    prefix(req, policy.replay(short(req)), replay)
    assert policy.replay(req)["plans"] == replay["plans"]
    assert (
        replay["recommendation_status"] == "comparison_only" and replay["selected_plan"] == "no_op"
    )
    neutral = Policy(base, heads()).replay(req)
    zero = Policy(base, heads(), replace(c, scale=0)).replay(req)
    assert neutral["plans"] == zero["plans"]
    for r, s in zip(ordered(req, replay), ordered(req, neutral), strict=True):
        assert r["dispatch"] == s["dispatch"] and r["stay_overrides"] == s["stay_overrides"]
    assert replay["plans"][0]["mean"] != neutral["plans"][0]["mean"]
    paths[0, 0, 1, 0, 4] += 1
    with pytest.raises(ValueError, match="Inconsistent"):
        batch(req, paths, base, heads(), history=True)


def test_prior_factual_adaptation_is_site_and_time_bound(tmp_path: Path) -> None:
    site = DEV.start
    base = GraphWorld()
    bundle = Bundle(
        base, heads(), {"graph-510": network("graph")}, datetime(2026, 9, 1, tzinfo=UTC)
    )
    hist = []
    for e in range(HISTORY):
        past = request(site, e, history=True)
        hist.append((past, outcomes(past, site, e, 1, history=True)[0]))
    policy = adapt(bundle, hist)["graph-510"]
    assert policy.scale == adapt(bundle, list(reversed(hist)))["graph-510"].scale
    c = policy.correction
    assert c and c.available_at == hist[-1][0].origin.at + timedelta(hours=8)
    with pytest.raises(ValueError, match="six"):
        adapt(bundle, hist[:-1])
    with pytest.raises(ValueError, match="non-overlapping"):
        adapt(bundle, [hist[0], *hist[:-1]])
    with pytest.raises(ValueError, match="non-overlapping"):
        adapt(bundle, [(request(site + 1, 0, history=True), hist[0][1]), *hist[1:]])
    with pytest.raises(ValueError, match="paired weights"):
        policy.replay(hist[-1][0])
    with pytest.raises(ValueError, match="paired weights"):
        policy.replay(request(site + 1))
    with pytest.raises(ValueError, match="paired weights"):
        replace(policy, weights={**heads(), "noise": heads()["noise"] + 1}).replay(request(site))
    with pytest.raises(ValueError, match="partition"):
        examples(tmp_path, DEV, base, heads())


def test_no_evidence_preserves_baseline_and_fitting_keeps_encoder_frozen() -> None:
    req = request(DEV.start, history=True)
    path = outcomes(req, DEV.start, 0, 1, history=True)[0]
    base = GraphWorld()
    b = batch(req, path, base, heads(), history=True)
    assert select_scale(b, torch.zeros_like(b.offset)) == 0
    empty = b._replace(trials=torch.zeros_like(b.trials), admitted=torch.zeros_like(b.admitted))
    assert select_scale(empty, torch.ones_like(b.offset)) == 0
    strong = b._replace(
        trials=torch.full_like(b.trials, 20), admitted=torch.full_like(b.admitted, 19)
    )
    assert select_scale(strong, torch.ones_like(b.offset)) > 0
    with torch.random.fork_rng(devices=[]):
        net, step, value = train("graph", 510, b, b, steps=3)
    assert step == 3 and np.isfinite(value) and net.out.weight.count_nonzero()
    assert all(p.grad is None for p in base.parameters())


def test_load_requires_exact_artifact(tmp_path: Path) -> None:
    path = tmp_path / "residual.pt"
    at = "2026-09-01T00:00:00+00:00"
    digest = save(
        path,
        {
            "base": GraphWorld().state_dict(),
            "weights": dump(heads()).decode(),
            "states": {name: network(kind).state_dict() for name, kind in KINDS.items()},
            "available_at": at,
            "method": ar.VERSION,
        },
    )
    (tmp_path / "manifest.json").write_bytes(
        dump(
            {
                "method": ar.VERSION,
                "scope": "synthetic_development",
                "sha256": digest,
                "available_at": at,
            }
        )
    )
    assert load(tmp_path).nets.keys() == KINDS.keys()
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValueError, match="fingerprint"):
        load(tmp_path)
