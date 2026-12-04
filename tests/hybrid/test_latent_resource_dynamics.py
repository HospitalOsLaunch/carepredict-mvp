"""Exercise the replay with synthetic resource histories and dated commitments."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from numpy.typing import NDArray
from pydantic import ValidationError

from hospitalos.latent_world.resource_dynamics import Arrival, Dynamics, fit_demand, learn_resources
from hospitalos.latent_world.resource_queue import allocate
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, heads, simulate
from scripts.check_latent_resource_dynamics import packet
from scripts.latent_bed_turnover_benchmark import check_conservation, graph
from scripts.latent_bed_turnover_data import eight_hours
from services.api.hybrid_app import create_app


def model_for(req: ScenarioRequest) -> Dynamics:
    model = learn_resources(req)
    assert model
    return model


def ready(req: ScenarioRequest, t: float = 0) -> dict[str, NDArray[np.float64]]:
    return {b.stay_id: np.full(req.samples, t, dtype=float) for b in req.departure_bookings}


@pytest.mark.parametrize(
    "bad",
    [
        "missing",
        "foreign_service",
        "future_service",
        "duplicate_service",
        "foreign_day",
        "duplicate_day",
        "unobserved",
        "unfinished_hour",
        "late_receipt",
        "overflow",
        "duplicate_active",
        "future_active",
        "conflict",
        "wrong_kind",
        "unknown_waiting",
        "late_pause",
        "overlapping_pause",
        "negative_pause",
        "past_pause",
        "future_inventory",
    ],
)
def test_reject_inconsistent_information(bad: str) -> None:
    raw = packet()
    at = raw["origin"]["at"]
    later = at + timedelta(hours=1)
    data = raw["resource_learning"]
    service = data["service_history"]
    stream = data["streams"][0]
    day = stream["history"][0]
    pause = {"start_at": at, "end_at": later, "available_at": at}
    stream["suspensions"] = [pause]
    if bad == "missing":
        del raw["resource_learning"]
    elif bad == "foreign_service":
        service[0]["hospital_id"] = "elsewhere"
    elif bad == "future_service":
        service[0].update(observed_until=later, available_at=later)
    elif bad == "duplicate_service":
        service.append(service[0])
    elif bad == "foreign_day":
        day["hospital_id"] = "elsewhere"
    elif bad == "duplicate_day":
        stream["history"].append(day)
    elif bad == "unobserved":
        day["counts"] = [None] * 24
    elif bad == "unfinished_hour":
        day["day_utc"] = at.date()
    elif bad == "late_receipt":
        day["available_at"] = later
    elif bad == "overflow":
        day["day_utc"] = date.max
    elif bad == "duplicate_active":
        data["active"] *= 2
    elif bad == "future_active":
        data["active"][0]["started_at"] = later
    elif bad == "conflict":
        raw["shared_resources"]["assets"][0]["blocks"] = [
            {"start_at": at, "end_at": later, "reason": "confirmed"}
        ]
    elif bad == "wrong_kind":
        stream["smr"] = ["transport0"]
    elif bad == "unknown_waiting":
        data["waiting"] = [{"id": "w", "stream_id": "unknown", "ready_at": at}]
    elif bad == "late_pause":
        pause["available_at"] = later
    elif bad == "overlapping_pause":
        stream["suspensions"] *= 2
    elif bad == "negative_pause":
        pause["start_at"] = later
    elif bad == "past_pause":
        pause["start_at"] = at - timedelta(minutes=1)
    else:
        data["observed_at"] = later
    with pytest.raises(ValidationError):
        ScenarioRequest.model_validate(raw)


def test_missing_hours_are_not_zero_and_traffic_is_bounded() -> None:
    raw = packet()
    s = raw["resource_learning"]["streams"][0]
    s["history"] = s["history"][:1]
    d = s["history"][0]
    d.update(day_utc=raw["origin"]["at"].date(), counts=[0, 4] + [None] * 22)
    data = ScenarioRequest.model_validate(raw).resource_learning
    assert data
    law = fit_demand(data.streams[0])
    assert (law.exposure_hours, law.requests) == (2, 4)
    assert law.rates_utc == (1, 3) + (2,) * 22
    d["counts"][1] = 100
    with pytest.raises(ValueError, match="budget"):
        learn_resources(ScenarioRequest.model_validate(raw))
    at = raw["origin"]["at"]
    s["suspensions"] = [{"start_at": at, "end_at": at + timedelta(days=1), "available_at": at}]
    assert not any(model_for(ScenarioRequest.model_validate(raw)).arrivals)


def test_partial_suspension_preserves_the_queue_and_unaffected_draws() -> None:
    raw = packet()
    at = raw["origin"]["at"]
    data = raw["resource_learning"]
    data["waiting"] = [
        {"id": "inherited", "stream_id": "outside", "ready_at": at - timedelta(hours=1)}
    ]
    full = model_for(ScenarioRequest.model_validate(raw))
    data["streams"][0]["suspensions"] = [
        {"start_at": at, "end_at": at + timedelta(minutes=155), "available_at": at}
    ]
    req = ScenarioRequest.model_validate(raw)
    paused = model_for(req)
    assert any(a.minute < 155 for path in full.arrivals for a in path)
    assert paused.arrivals == tuple(
        tuple(a for a in path if a.minute >= 155) for path in full.arrivals
    )
    assert paused.report["waiting_at_inventory"] == 1 and len(paused.report["suspensions"]) == 1
    result = allocate(req, ready(req), None, paused)
    for trace in result.examples:
        assert trace[1]["inherited"] and trace[1]["start_min"] == trace[0]["end_min"]
    assert result.report(req, result, None)["resource_steps"][4]["external_arrivals"] == 0
    raw["samples"] *= 2
    assert model_for(ScenarioRequest.model_validate(raw)).arrivals[: req.samples] == paused.arrivals


def test_remaining_lifetime_and_paired_service_follow_the_job_across_priorities() -> None:
    raw = packet()
    raw["resource_learning"]["streams"] = []
    req = ScenarioRequest.model_validate(raw)
    model = model_for(req)
    law = model.laws["transport"]
    assert law.right_censored > 0 and law.completed + law.right_censored == 240
    assert abs(law.shape - 1.7) < 0.35 and abs(law.scale_minutes - 90) < 10
    active = model.report["active"][0]
    assert active["elapsed_minutes"] == 45
    median = (45**law.shape + law.scale_minutes**law.shape * np.log(2)) ** (1 / law.shape) - 45
    assert active["remaining_minutes"][1] == pytest.approx(median)
    a = allocate(req, ready(req), None, model)
    b = allocate(req, ready(req), "U1", model)
    for x, y in zip(a.examples, b.examples, strict=True):
        assert x[0] == y[0] and x[1]["stay_id"] != y[1]["stay_id"]
        for trace in (x, y):
            assert (
                trace[0]["end_min"]
                == trace[1]["start_min"]
                < trace[1]["end_min"]
                == trace[2]["start_min"]
            )
        assert {e["stay_id"]: e["end_min"] - e["start_min"] for e in x[1:]} == pytest.approx(
            {e["stay_id"]: e["end_min"] - e["start_min"] for e in y[1:]}
        )
    times = np.array(
        [
            model.duration(req.seed, i, "transport", "active", "transport0", 45)
            for i in range(req.samples)
        ]
    )
    np.testing.assert_allclose(a.exits["U0-S0"], times)
    for i, step in enumerate(a.report(req, a, None)["resource_steps"], 1):
        t = i * 30
        end = times + sum(
            np.array(
                [model.duration(req.seed, j, "transport", "job", key) for j in range(req.samples)]
            )
            for key in a.exits
        )
        r = step["resources"]["transport"]
        assert r["mean_free"] == np.mean(end < t)
        assert r["probability_none_usable"] == np.mean(end >= t)
        assert r["mean_starts"] == sum(np.mean(v < t) for v in a.exits.values())
        assert r["mean_releases"] == r["mean_starts"] + r["mean_free"]


def test_never_use_future_duration_or_priority_arrival_to_fill_a_gap() -> None:
    raw = packet()
    at = raw["origin"]["at"]
    raw["resource_learning"].update(active=[], streams=[])
    raw["shared_resources"]["assets"][0]["blocks"] = [
        {
            "start_at": at + timedelta(minutes=60),
            "end_at": at + timedelta(minutes=90),
            "reason": "confirmed",
        }
    ]
    req = ScenarioRequest.model_validate(raw)
    result = allocate(req, ready(req), None)
    assert np.all(result.exits["U0-S0"] == 90)
    steps = result.report(req, result, None)["resource_steps"]
    assert steps[0]["resources"]["transport"]["mean_free"] == 1
    assert steps[0]["resources"]["transport"]["mean_usable"] == 0
    assert steps[1]["resources"]["transport"]["mean_free"] == 1
    assert steps[2]["resources"]["transport"]["mean_free"] == 0
    assert steps[2]["resources"]["transport"]["mean_starts"] == 0
    assert steps[3]["resources"]["transport"]["mean_starts"] >= 1
    raw["departure_bookings"][0]["transport_at"]["hold_minutes"] = 60
    req = ScenarioRequest.model_validate(raw)
    times = ready(req)
    times["U1-S0"][:] = 1
    fixed = allocate(req, times, "U1")
    assert np.all(fixed.exits["U0-S0"] == 0) and np.all(fixed.exits["U1-S0"] == 90)


def test_joint_background_demand_during_receipt_lag_and_wait_accounting() -> None:
    raw = packet()
    at = raw["origin"]["at"]
    decision = at + timedelta(minutes=35)
    raw["origin"]["at"] = decision
    inv = raw["shared_resources"]
    inv["available_at"] = decision
    inv["assets"] = [
        *inv["assets"],
        {
            "id": "B",
            "kind": "smr",
            "blocks": [
                {"start_at": at, "end_at": decision + timedelta(minutes=30), "reason": "confirmed"}
            ],
        },
    ]
    data = raw["resource_learning"]
    data["active"] = []
    data["streams"][0]["smr"] = ["B"]
    data["service_history"] += [{**r, "resource": "smr"} for r in data["service_history"]]
    for booking in raw["departure_bookings"]:
        booking["transport_at"]["earliest_at"] = decision
        booking["smr_at"] = {
            "earliest_at": decision,
            "compatible": ["B"],
            "hold_minutes": "learned",
        }
    req = ScenarioRequest.model_validate(raw)
    model = model_for(req)
    assert any(a.minute < 35 for path in model.arrivals for a in path)
    arrivals = ((Arrival("@early", "outside", 12), Arrival("@late", "outside", 90)),) * req.samples
    result = allocate(req, ready(req, 35), None, replace(model, arrivals=arrivals))
    assert set(result.exits) == {"U0-S0", "U1-S0"}
    for trace in result.examples:
        assert len(trace) == 8
        assert {x["request_id"] for x in trace[:2]} == {"@early"}
        assert {x["start_min"] for x in trace[:2]} == {65}
        for asset in ("transport0", "B"):
            used = [x for x in trace if x["asset_id"] == asset]
            assert all(a["end_min"] <= b["start_min"] for a, b in zip(used, used[1:], strict=False))
    steps = result.report(req, result, None)["resource_steps"]
    assert steps[0]["external_arrivals"] == 0
    assert steps[0]["external_waiting"] == 1
    assert steps[0]["external_wait_minutes"] == 30
    assert steps[1]["external_arrivals"] == 1
    assert all(s["external_added_wait_minutes"] == 0 for s in steps)


def test_resource_paths_and_census_conserve_the_same_h4_prefix() -> None:
    req = ScenarioRequest.model_validate(packet())
    weights, model = heads(), graph()
    paths = []
    reports = []
    for r in (req, eight_hours(req)):
        tape = common_tape(r, weights)
        allocation = tape.census.dispatch(r, (), "U1")
        assert allocation
        path = simulate(r, model, (), weights, tape, allocation=allocation)
        check_conservation(r, path)
        paths.append(path)
        reports.append(allocation.report(r, allocation, None)["resource_steps"])
        for b in r.departure_bookings:
            np.testing.assert_array_equal(
                tape.census.booked_steps(r, b, (), allocation),
                np.searchsorted(tape.census.grid, allocation.exits[b.stay_id], side="right"),
            )
    assert reports[0] == reports[1][: req.steps]
    np.testing.assert_allclose(paths[0], paths[1][: req.steps], rtol=1e-6, atol=1e-6)


def test_archive_tracks_local_fit_without_changing_graph_or_enabling_live(tmp_path: Path) -> None:
    req = ScenarioRequest.model_validate(packet())
    url = "/hybrid/latent/scenarios"
    body = req.model_dump(mode="json")
    with TestClient(
        create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "db")
    ) as client:
        assert client.post(url, json=body).status_code == 422

        def replay() -> dict[str, Any]:
            response = client.post(url + "/replay", json=body)
            assert response.status_code == 200, response.text
            result: dict[str, Any] = response.json()
            return result

        first = replay()
        assert first == replay()
        assert (
            first["reference_key"] is None and first["recommendation_status"] == "comparison_only"
        )
        assert all(
            not p["available_to_recommend"] and len(p["dispatch"]["resource_steps"]) == 8
            for p in first["plans"]
        )
        assert "service_history" not in first["resource_learning"]
        data = body["resource_learning"]
        data["streams"][0]["history"][0]["counts"][0] += 1
        changed = replay()
        assert first["bundle_id"] != changed["bundle_id"]
        assert first["graph_sha256"] == changed["graph_sha256"]
        assert client.get(url + "/" + first["forecast_id"]).json() == first
        data["service_history"] = data["service_history"][:4]
        assert client.post(url + "/replay", json=body).status_code == 422


def test_unseen_demand_cannot_change_an_earlier_assignment_and_priority_can_displace_it() -> None:
    raw = packet()
    raw["resource_learning"]["active"] = []
    req = ScenarioRequest.model_validate(raw)
    model = model_for(req)
    # An external job ready before both units can never be displaced retroactively.
    early = replace(model, arrivals=((Arrival("@first", "outside", 1),),) * req.samples)
    times = ready(req, 2)
    before = allocate(req, times, "U1", early)
    assert all(t[0]["request_id"] == "@first" and t[0]["start_min"] == 1 for t in before.examples)
    # A later request cannot affect the decision already taken at minute 2.
    later = replace(model, arrivals=((Arrival("@later", "outside", 3),),) * req.samples)
    times["U1-S0"][:] = 4
    baseline = allocate(req, times, None, later)
    priority = allocate(req, times, "U1", later)
    assert np.all(baseline.exits["U0-S0"] == 2) and np.all(priority.exits["U0-S0"] == 2)
    assert np.any(priority.exits["U1-S0"] < baseline.exits["U1-S0"])
    assert (
        priority.report(req, baseline, "U1")["resource_steps"][-1]["external_added_wait_minutes"]
        > 0
    )
