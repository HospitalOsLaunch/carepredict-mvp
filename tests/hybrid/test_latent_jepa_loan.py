from __future__ import annotations

import numpy as np
import torch

from hospitalos.latent_world.contract import Commitment, ForecastRequest, tensors
from hospitalos.latent_world.jepa import HierarchicalWorld
from hospitalos.latent_world.learning import BOUNDS
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, explore, simulate
from scripts.evaluate_latent_world import pack
from scripts.latent_flow_benchmark import make_requests
from scripts.latent_jepa_loan import (
    KEEP,
    Outcome,
    consequences,
    guarded_choice,
    loan_menu,
    margin_choice,
    staffing_intervals,
)
from scripts.latent_ward_stream import START, simulate_site


def test_future_is_only_used_by_the_target_and_committed_exposure_is_preserved() -> None:
    torch.manual_seed(251)
    model = HierarchicalWorld()
    batch = simulate_site(683, 2, stream=13, nodes=2)
    x, y, _ = pack(batch)
    before = model(*x, BOUNDS).detach()
    target_parameters = list(model.target_observation.parameters())
    old = target_parameters[0].detach().clone()
    opt = torch.optim.Adam(model.parameters(), lr=0.01)
    torch.autograd.backward(model.objective(x, y, BOUNDS))
    assert all(p.grad is None for p in target_parameters)
    assert torch.equal(before, model(*x, BOUNDS))
    opt.step()
    model.update_targets()
    assert not torch.equal(old, target_parameters[0])
    no_inherited = torch.zeros_like(x[3])
    explicit = model(x[0], x[1], x[2], no_inherited, x[3] + x[4], x[5], BOUNDS)
    assert torch.allclose(model(*x, BOUNDS), explicit)
    # The candidate also consumes the normal public contract for marked, fractional-time moves.
    o = batch.origin(0, 683, START)
    fields, bounds = tensors(ForecastRequest(origin=o))
    assert model(*fields, bounds).shape == (1, 8, 2, 3)


def test_guarded_choice_abstains_on_a_risky_improvement_and_breaks_ties_to_keep() -> None:
    keep = Outcome(np.array([100.0] * 4), np.array([8.0] * 4), np.array([140.0] * 4))
    risky = Outcome(np.zeros(4), np.array([8.0, 8.0, 8.0, 30.0]), np.zeros(4))
    safe = Outcome(np.ones(4), np.array([8.0] * 4), np.ones(4))
    assert guarded_choice({KEEP: keep, "tied": keep, "risky": risky}) == KEEP
    assert guarded_choice({KEEP: keep, "risky": risky, "later": safe}) == "later"


def test_exact_inherited_staffing_floor_and_equal_duration() -> None:
    initial = make_requests(680, 1, 730, nodes=2)[0]
    wards = tuple(w.model_copy(update={"nurses": 3.0}) for w in initial.origin.wards)
    outstanding = Commitment(
        commitment_id="known",
        available_at=initial.origin.at,
        source="U0",
        target="U1",
        start_min=0.0,
        end_min=15.0,
        fte=0.5,
    )
    origin = initial.origin.model_copy(update={"wards": wards, "commitments": (outstanding,)})
    req = loan_menu(initial.model_copy(update={"origin": origin}))
    assert [p.id for p in req.plans] == ["loan-plus-30"]
    move = req.plans[0].moves[0]
    assert move.end_min - move.start_min == 120.0
    t, before, after = staffing_intervals(req, (move,))
    assert tuple(t) == (0.0, 15.0, 30.0, 150.0)
    np.testing.assert_allclose(before[:, 0], [2.5, 3, 3, 3])
    np.testing.assert_allclose(after[:, 0], [2.5, 3, 2, 3])
    assert margin_choice(req) == KEEP


def test_benchmark_native_choice_and_means_match_cockpit() -> None:
    from pathlib import Path

    from hospitalos.latent_world import learning
    from hospitalos.latent_world.learning import decode_blob, load_net
    from hospitalos.latent_world.scenarios import heads

    net = load_net(
        decode_blob(Path(learning.__file__).with_name("synthetic_initial.pt").read_bytes())[
            "weights"
        ]
    )
    base = make_requests(680, 1, 730, nodes=2)[0]
    req = loan_menu(ScenarioRequest.model_validate(base.model_dump()))
    assert len(req.plans) == 2
    weights = heads()
    native = explore(req, net, 0, weights)
    tape = common_tape(req, weights)
    menu = {KEEP: (), **{p.id: p.moves for p in req.plans}}
    scores = {
        pid: consequences(req, simulate(req, net, moves, weights, tape))
        for pid, moves in menu.items()
    }
    assert native["selected_plan"] == min(
        scores, key=lambda pid: float(scores[pid].network_wait.mean())
    )
    for plan in native["plans"]:
        assert np.isclose(
            plan["expected_wait_patient_minutes"], scores[plan["id"]].network_wait.mean()
        )
