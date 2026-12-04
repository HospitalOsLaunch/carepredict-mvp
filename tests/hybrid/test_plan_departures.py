"""Plan-conditioned stay laws, physical departures and immutable delivery."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world import learning
from hospitalos.latent_world.departures import sampled_exits, stay_parameters
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, endpoints, explore, heads, simulate
from scripts.evaluate_latent_factual_decisions import booked_case
from scripts.latent_flow_benchmark import make_requests
from services.api.hybrid_app import create_app

API = "/hybrid/latent/scenarios"


def case(binding: Literal["transport", "smr"] = "transport", lag: int = 0) -> ScenarioRequest:
    req = booked_case(make_requests(177, 1, 76)[0], binding)
    raw = req.model_dump()
    raw["origin"]["at"] += timedelta(minutes=lag)
    raw.update(
        generate_plans=False,
        plans=[
            {"id": "transport", "departure_offer_ids": ["transport"]},
            {"id": "smr", "departure_offer_ids": ["smr"]},
            {"id": "both", "departure_offer_ids": ["transport", "smr"]},
        ],
    )
    return ScenarioRequest.model_validate(raw)


@pytest.mark.parametrize("binding", ["transport", "smr"])
@pytest.mark.parametrize("route", [API, API + "/replay"])
def test_plan_law_and_archive(
    tmp_path: Path, binding: Literal["transport", "smr"], route: str
) -> None:
    req = case(binding)
    body = req.model_dump(mode="json")
    with TestClient(create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "db")) as c:
        response = c.post(route, json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert c.get(f"{API}/{result['forecast_id']}").json() == result
        assert c.post(route, json=body).json() == result
    plans = {p["id"]: p for p in result["plans"]}
    assert plans["no_op"]["stay_overrides"] == []
    stay_id = req.departure_bookings[0].stay_id
    original = next(s for s in result["stays"] if s["id"] == stay_id)
    nonbinding = "smr" if binding == "transport" else "transport"
    assert plans[nonbinding]["stay_overrides"] == [original]
    assert plans[nonbinding]["mean"] == plans["no_op"]["mean"]
    for row, opening in [
        (original, 435),
        (plans[binding]["stay_overrides"][0], 330),
        (plans["both"]["stay_overrides"][0], 300),
    ]:
        assert row["id"] == stay_id
        assert row["probability_still_present"] == 1
        assert row["remaining_p10_p50_p90_hours"][1] == pytest.approx((opening + 15) / 60)
        assert row["remaining_interval80_hours"] == row["remaining_p10_p50_p90_hours"][::2]
        assert row["total_interval80_hours"] == pytest.approx(
            [row["elapsed_hours"] + h for h in row["remaining_interval80_hours"]]
        )
        assert row["exit_within_horizon"] == pytest.approx(1 - 2 ** (-(480 - opening) / 15))
        assert sum(row["exit_draws_by_step"][: opening // 30]) == 0
    assert plans[binding]["mean"] != plans["no_op"]["mean"]


def test_all_draws_reconcile_initial_and_later_admissions_even_across_gap() -> None:
    req = case(lag=35)
    weights = heads()
    model = learning.load_net(
        learning.decode_blob(
            Path(learning.__file__).with_name("synthetic_initial.pt").read_bytes()
        )["weights"]
    )
    result = explore(req, model, 0)
    tape = common_tape(req, weights)
    stop = np.array(endpoints(req))
    bridge = len(stop) - req.steps
    units = {w.id: i for i, w in enumerate(req.origin.wards)}
    scale, shape = stay_parameters(None, np.asarray(weights["stay"]))
    later_exits = 0.0
    for plan in result["plans"]:
        accepted = tuple(o["id"] for o in plan["departure_offers"])
        path = simulate(req, model, (), weights, tape, departure_offer_ids=accepted)
        rows = {s["id"]: s for s in result["stays"]}
        rows.update({s["id"]: s for s in plan["stay_overrides"]})
        # Rebuild all initial departures independently of the aggregate counter.
        initial = np.zeros_like(path[..., 5])
        booked = req.departure_bookings[0]
        for stay in req.stays:
            row = rows[stay.id]
            if stay.id == booked.stay_id:
                opening = (booked.opens_at(accepted) - req.origin.observed_at).total_seconds() / 60
                steps = np.searchsorted(stop, opening + tape.census.handoffs[stay.id], side="right")
                assert row["remaining_p10_p50_p90_hours"][1] == pytest.approx(
                    (opening - 35 + 15) / 60
                )
            else:
                steps = tape.census.fixed_steps[stay.id]
            assert row["present_draws"] == int((steps >= bridge).sum())
            assert sum(row["exit_draws_by_step"]) <= row["present_draws"]
            assert row["example_exit_steps"] == [
                None if k == len(stop) else max(-1, int(k) - bridge) for k in steps[:3]
            ]
            for h in range(len(stop)):
                initial[h, :, units[stay.unit_id]] += steps == h
                if h >= bridge:
                    assert row["exit_draws_by_step"][h - bridge] == int((steps == h).sum())
        # Reconstruct departures from each cohort admitted since the measurement.
        later = np.zeros_like(initial)
        for admitted_at in range(len(stop)):
            remaining = path[admitted_at, :, :, 4].copy()
            for h in range(admitted_at + 1, len(stop)):
                a, b = (stop[[h - 1, h]] - stop[admitted_at]) / 60
                p = -np.expm1(-((b / scale) ** shape - (a / scale) ** shape))
                u = np.clip(tape.exit[h, admitted_at], 1e-12, 1 - 1e-12)
                left = binom.ppf(u, remaining, p)
                remaining -= left
                later[h] += left
        later_exits += float(later[bridge:].sum())
        np.testing.assert_array_equal(initial + later, path[..., 5])
        np.testing.assert_array_equal(np.array(plan["mean"])[..., 5], path[bridge:, ..., 5].mean(1))
        np.testing.assert_array_equal(
            np.array(plan["examples"])[..., 5], path[bridge:, :3, :, 5].transpose(1, 0, 2)
        )
    assert later_exits > 0


def test_gap_and_horizon_boundaries_are_not_future_departures() -> None:
    # Two bridge intervals, eight prospective intervals and a beyond-horizon sentinel.
    assert sampled_exits(np.array([1, 2, 10, 9]), 2, 8) == {
        "present_draws": 3,
        "exit_draws_by_step": [1, 0, 0, 0, 0, 0, 0, 1],
        "example_exit_steps": [-1, 0, None],
    }


def test_two_stays_auto_offers_and_h24_are_conditioned_independently(tmp_path: Path) -> None:
    raw = case().model_dump()
    first = raw["departure_bookings"][0]
    second_id = next(s["id"] for s in raw["stays"] if s["id"] != first["stay_id"])
    at = raw["origin"]["at"]
    first.update(transport_at=at + timedelta(hours=30))
    second = {
        **first,
        "stay_id": second_id,
        "offers": [{**first["offers"][0], "id": "other"}],
    }
    raw.update(
        departure_bookings=[first, second],
        generate_plans=True,
        plans=[{"id": "pair", "departure_offer_ids": ["transport", "other"]}],
    )
    req = ScenarioRequest.model_validate(raw)
    with TestClient(create_app(clock=lambda: at, latent_database=tmp_path / "db")) as c:
        result = c.post(API, json=req.model_dump(mode="json")).json()
    reference = {s["id"]: s for s in result["stays"]}
    assert reference[first["stay_id"]]["exit_within_24h"] == 0
    plans = {p["id"]: p for p in result["plans"]}
    assert {s["id"] for s in plans["pair"]["stay_overrides"]} == {first["stay_id"], second_id}
    auto = next(
        p
        for p in plans.values()
        if p["id"].startswith("auto-departure") and p["departure_offers"][0]["id"] == "transport"
    )
    (changed,) = auto["stay_overrides"]
    assert changed["id"] == first["stay_id"] and changed["exit_within_24h"] > 0.99
    assert all(not p["stay_overrides"] for p in plans.values() if not p["departure_offers"])


def test_replay_revision_preserves_issued_links_and_live_retries(tmp_path: Path) -> None:
    req = case()
    body = req.model_dump(mode="json")
    headers = {"Idempotency-Key": "same-delivery"}
    with TestClient(create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "db")) as c:
        saved = c.post(API + "/replay", json=body).json()
        live = c.post(API, json=body, headers=headers).json()
        with patch("hospitalos.latent_world.scenarios.ENGINE_REVISION", "next"):
            revised = c.post(API + "/replay", json=body).json()
            assert revised["forecast_id"] != saved["forecast_id"]
            assert c.get(f"{API}/{saved['forecast_id']}").json() == saved
            assert c.post(API, json=body, headers=headers).json() == live


def test_h4_open_booking_conditions_on_presence_after_late_measurement(tmp_path: Path) -> None:
    raw = case(lag=35).model_dump()
    at = raw["origin"]["at"]
    measurement = at - timedelta(minutes=35)
    raw["horizon_hours"] = 4
    raw["plans"] = []
    for bulletin in raw["context"].values():
        for key in ("programmed_activity", "weather_anomaly", "gathering_activity"):
            bulletin[key] = bulletin[key][:8]
    booking = raw["departure_bookings"][0]
    booking.update(transport_at=measurement, smr_at=measurement, offers=[])
    req = ScenarioRequest.model_validate(raw)
    with TestClient(create_app(clock=lambda: at, latent_database=tmp_path / "db")) as c:
        result = c.post(API, json=req.model_dump(mode="json")).json()
    row = next(s for s in result["stays"] if s["id"] == booking["stay_id"])
    assert row["probability_still_present"] == pytest.approx(2 ** (-35 / 15))
    assert row["remaining_p10_p50_p90_hours"][1] == pytest.approx(0.25)
    assert row["exit_within_horizon"] == pytest.approx(1 - 2 ** (-240 / 15))
    assert 0 < row["present_draws"] < req.samples
    assert len(row["exit_draws_by_step"]) == 8
    assert sum(row["exit_draws_by_step"]) <= row["present_draws"]
