"""Two-clock invariants of the stochastic receipt-time cockpit."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import ForecastRequest, Move
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import (
    available_staff,
    common_tape,
    events,
    explore,
    heads,
    simulate,
)
from scripts.latent_flow_benchmark import make_requests


@pytest.fixture(scope="module")
def model() -> GraphWorld:
    pack = learning.decode_blob(
        Path(learning.__file__).with_name("synthetic_initial.pt").read_bytes()
    )
    return learning.load_net(pack["weights"])


def delayed(lag: int) -> ScenarioRequest:
    original = make_requests(181, 1, 87)[0]
    raw = original.model_dump(mode="json")
    issue = original.origin.at + timedelta(minutes=lag)
    raw["origin"]["history"][-1]["available_at"] = issue.isoformat()
    raw["origin"]["at"] = issue.isoformat()
    raw["generate_plans"] = False
    raw["samples"] = 12
    return ScenarioRequest.model_validate(raw)


@pytest.mark.parametrize("lag", [0, 7, 35, 65, 241])
def test_past_is_shared_and_all_samples_conserve_patients(model: GraphWorld, lag: int) -> None:
    req = delayed(lag)
    obs = req.origin.observed_at
    decision = req.origin.at
    result = explore(req, model, 4)
    assert result["origin"] == decision.isoformat()
    assert result["model_version"] == 4
    assert result["observed_at"] == obs.isoformat()
    assert result["target_times"] == [
        (decision + timedelta(minutes=30 * h)).isoformat() for h in range(1, 9)
    ]
    prefix = result["retrospective"]
    assert len(prefix) == (lag + 29) // 30
    if lag:
        assert prefix[-1]["at"] == decision.isoformat()
        assert result["decision_state_mean"] == np.array(prefix[-1]["mean"])[:, :3].tolist()
        with pytest.raises(ValidationError, match="Delayed origins"):
            ForecastRequest(origin=req.origin)
    else:
        assert result["decision_state_mean"] == result["observed_state"]

    tape = common_tape(req, heads())
    physical = simulate(req, model, (), heads(), tape)
    intervention = simulate(req, model, req.plans[0].moves, heads(), tape)
    b = len(prefix)
    np.testing.assert_array_equal(intervention[:b], physical[:b])
    np.testing.assert_array_equal(physical[..., 3:4], intervention[..., 3:4])
    assert np.any(intervention[b:] != physical[b:])
    initial = np.array(result["observed_state"])
    for path in (physical, intervention):
        previous = np.broadcast_to(initial, (req.samples, *initial.shape))
        for step in path:
            np.testing.assert_equal(step[..., 0], previous[..., 0] + step[..., 3] - step[..., 4])
            np.testing.assert_equal(step[..., 1], previous[..., 1] + step[..., 4] - step[..., 5])
            assert np.isfinite(step).all() and (step >= 0).all()
            assert (step[..., 1] <= np.array([w.beds for w in req.origin.wards])).all()
            previous = step[..., :3]
    flags = events(req, initial)
    assert {(t["unit_id"], t["resource"]) for t in result["observed_tensions"]} == {
        (req.origin.wards[u].id, result["risk_resources"][r]) for u, r in np.argwhere(flags)
    }
    for plan in result["plans"]:
        assert (
            abs(
                np.array(plan["first_incident_mass"]).sum()
                + plan["no_new_incident_probability"]
                - 1
            )
            < 1e-10
        )
        assert all(a["at"] > req.origin.at.isoformat() for a in plan["alerts"])
    for s in result["stays"]:
        assert 0 <= s["probability_still_present"] <= 1
        if lag:
            assert s["probability_still_present"] < 1


def test_elapsed_interval_cannot_use_future_bulletin_or_roster(model: GraphWorld) -> None:
    req = delayed(65)
    raw = req.model_dump(mode="json")
    baseline = explore(req, model, 0)
    for bulletin in raw["context"].values():
        bulletin.update(gathering_activity=[3.0] * 8, issued_at=req.origin.at.isoformat())
    changed = explore(ScenarioRequest.model_validate(raw), model, 0)
    assert baseline["retrospective"] == changed["retrospective"]
    assert baseline["arrival_expectations"] != changed["arrival_expectations"]
    raw["stays"][0].update(
        admitted_at=req.origin.at.isoformat(), available_at=req.origin.at.isoformat()
    )
    with pytest.raises(ValidationError, match="Stay identity"):
        ScenarioRequest.model_validate(raw)
    raw = req.model_dump(mode="json")
    raw["origin"]["history"][-1]["available_at"] = (
        req.origin.at + timedelta(seconds=1)
    ).isoformat()
    with pytest.raises(ValidationError, match="received by this origin"):
        ScenarioRequest.model_validate(raw)


def test_historical_allocations_keep_absolute_expiry_on_refresh() -> None:
    req = delayed(35)
    raw = req.model_dump(mode="json")
    raw["plans"] = []
    edge = req.origin.edges[0]
    obs = req.origin.observed_at
    raw["origin"]["commitments"] = [
        {
            "source": edge.source,
            "target": edge.target,
            "fte": 1.0,
            "start_min": 0.0,
            "end_min": 60.0,
            "available_at": obs.isoformat(),
            "reference_at": obs.isoformat(),
            "commitment_id": "already-on-duty",
        }
    ]
    req = ScenarioRequest.model_validate(raw)
    idx = next(i for i, w in enumerate(req.origin.wards) if w.id == edge.target)
    chart = available_staff(req, ())
    # 0..30, 30..35, 35..65. Only 25 minutes of the half-hour after decision remain.
    extra = chart[:, idx] - req.origin.wards[idx].nurses
    np.testing.assert_allclose(extra[:3], [1.0, 1.0, 25 / 30])
    np.testing.assert_allclose(extra[3:], 0)
    move = Move(source=edge.source, target=edge.target, fte=0.25, start_min=0.0, end_min=60.0)
    diff = (available_staff(req, (move,)) - chart)[:, idx]
    np.testing.assert_allclose(diff[:4], [0.0, 0.0, 0.25, 0.25])
    # A new physical snapshot seven minutes later must not move the existing expiry.
    later = deepcopy(raw)
    for f in later["origin"]["history"]:
        f["at"] = (datetime.fromisoformat(f["at"]) + timedelta(minutes=7)).isoformat()
        f["available_at"] = max(
            datetime.fromisoformat(f["available_at"]), datetime.fromisoformat(f["at"])
        ).isoformat()
    refresh = ScenarioRequest.model_validate(later)
    assert (
        refresh.origin.decision_commitments()[0].end_min
        == req.origin.decision_commitments()[0].end_min
        == 25.0
    )


def test_retro_tape_memory_guard_precedes_allocation() -> None:
    req = delayed(35)
    raw = req.model_dump(mode="json")
    raw["origin"]["at"] = (req.origin.observed_at + timedelta(days=500)).isoformat()
    with pytest.raises(ValidationError, match="cohort tape"):
        ScenarioRequest.model_validate(raw)


@pytest.mark.parametrize("boundary_minutes", [0, 30])
def test_epsilon_lag_preserves_paired_draws_and_decision(
    model: GraphWorld, boundary_minutes: int
) -> None:
    for origin in make_requests(181, 3, 87):
        raw = origin.model_dump(mode="json")
        raw["samples"] = 48
        forecasts = []
        for extra_us in (0, 1):
            t = origin.origin.at + timedelta(minutes=boundary_minutes, microseconds=extra_us)
            raw["origin"]["at"] = t.isoformat()
            req = ScenarioRequest.model_validate(raw)
            forecasts.append(explore(req, model, 0))
        a, b = forecasts
        assert a["selected_plan"] == b["selected_plan"]
        for left, right in zip(a["plans"], b["plans"], strict=True):
            assert left["id"] == right["id"]
            np.testing.assert_array_equal(left["risks"], right["risks"])
            np.testing.assert_array_equal(left["first_incident_mass"], right["first_incident_mass"])
            # Work noise over one microsecond has std proportional to sqrt(dt).
            np.testing.assert_allclose(left["mean"], right["mean"], atol=0.001, rtol=1e-6)


def test_alternate_executable_slot_preserves_endpoints_and_skips_duplicates(
    model: GraphWorld,
) -> None:
    raw = delayed(7).model_dump(mode="json")
    raw.update(generate_plans=True, plans=[])
    req = ScenarioRequest.model_validate(raw)
    out = explore(req, model, 0, next_action_minute=23.0)
    deferred = [p for p in out["plans"] if p["id"].endswith("-next-slot")]
    assert deferred
    for p in deferred:
        original = next(q for q in out["plans"] if q["id"] + "-next-slot" == p["id"])
        for previous, move in zip(original["moves"], p["moves"], strict=True):
            assert move == {
                **previous,
                "start_min": 23.0 if previous["start_min"] == 0 else previous["start_min"],
            }
    raw["plans"] = [{"id": "provided", "moves": deferred[0]["moves"]}]
    unique = explore(ScenarioRequest.model_validate(raw), model, 0, next_action_minute=23.0)
    assert sum(p["moves"] == deferred[0]["moves"] for p in unique["plans"]) == 1
