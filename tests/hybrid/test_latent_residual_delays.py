"""Synthetic development checks for dated residual delays in the scenario engine."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world import scenarios
from hospitalos.latent_world.departures import stay_forecasts
from hospitalos.latent_world.residual_delays import DelayObservation, fit, learn, uniform
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, heads, simulate
from hospitalos.latent_world.turnover import CleaningQueue
from scripts.latent_bed_turnover_benchmark import check_conservation, graph
from scripts.latent_bed_turnover_data import eight_hours, shifts
from services.api.hybrid_app import create_app

API = "/hybrid/latent/scenarios"


def packet() -> dict[str, Any]:
    base = next(shifts(2146))
    raw = base.model_dump()
    at = base.origin.observed_at
    raw["origin"]["at"] = at + timedelta(minutes=35)
    rows = []
    for resource, factor in [("transport", 2), ("smr", 3), ("cleaning", 1)]:
        for i, duration in enumerate([10, 20, 25, 30, 35, 40, 60, 75]):
            rows.append(
                {
                    "operation_id": str(i),
                    "hospital_id": base.origin.hospital_id,
                    "resource": resource,
                    "started_at": at - timedelta(minutes=duration * factor),
                    "observed_until": at,
                    "available_at": at + timedelta(minutes=20),
                    "status": "right_censored" if i in (4, 7) else "completed",
                }
            )
    raw["delay_learning"] = {"history": rows}
    for j in raw["bed_turnover"]["jobs"]:
        j["expected_ready_at"] = None
    raw["generate_plans"] = False
    raw["samples"] = 128
    raw["departure_bookings"] = [
        {
            "stay_id": base.stays[0].id,
            "ready_at": at,
            "available_at": at,
            "transport_at": {
                "requested_at": at - timedelta(minutes=25),
                "earliest_at": at + timedelta(minutes=90),
            },
            "smr_at": {
                "requested_at": at - timedelta(minutes=50),
                "earliest_at": at + timedelta(minutes=95),
            },
            "handoff_median_minutes": 15,
            "offers": [
                {
                    "id": k,
                    "resource": k,
                    "available_at": at,
                    "accept_at": at + timedelta(minutes=45),
                    "slot_at": at + timedelta(minutes=60),
                }
                for k in ("transport", "smr")
            ],
        }
    ]
    raw["plans"] = [
        {"id": "one", "departure_offer_ids": ["transport"]},
        {"id": "both", "departure_offer_ids": ["transport", "smr"]},
    ]
    return raw


def test_censored_fit_score_and_conditional_survival() -> None:
    rows = [DelayObservation.model_validate(r) for r in packet()["delay_learning"]["history"][:8]]
    law = fit(rows)
    t = np.array([(r.observed_until - r.started_at).total_seconds() / 60 for r in rows])
    w = (t / law.scale_minutes) ** law.shape
    assert w.sum() == pytest.approx(6)
    completed = np.array([r.status == "completed" for r in rows])
    assert 6 / law.shape + np.log(t[completed]).sum() == pytest.approx(w @ np.log(t))
    assert law.scale_minutes > fit([r for r in rows if r.status == "completed"]).scale_minutes
    for age in [0, 60, 10000]:
        p = np.array([0.1, 0.5, 0.9])
        q = law.remaining(age, p)
        hazard = ((age + q) / law.scale_minutes) ** law.shape - (
            age / law.scale_minutes
        ) ** law.shape
        np.testing.assert_allclose(-np.expm1(-hazard), p)
    with pytest.raises(ValueError, match="five completions"):
        fit(rows[:4])


@pytest.mark.parametrize(
    "bad",
    [
        "site",
        "receipt",
        "future",
        "duplicate",
        "clock",
        "cancelled",
        "pending",
        "history",
        "missing",
        "eta",
    ],
)
def test_reject_incompatible_evidence(bad: str) -> None:
    raw = packet()
    rows = raw["delay_learning"]["history"]
    row = rows[0]
    if bad == "site":
        row["hospital_id"] = "elsewhere"
    elif bad == "receipt":
        row["available_at"] = raw["origin"]["at"] + timedelta(seconds=1)
    elif bad == "future":
        row["observed_until"] = row["available_at"]
    elif bad == "duplicate":
        rows.append(row)
    elif bad == "clock":
        row["started_at"] = row["observed_until"].replace(tzinfo=None)
    elif bad == "cancelled":
        row["status"] = "cancelled"
    elif bad == "pending":
        raw["departure_bookings"][0]["smr_at"]["requested_at"] = raw["origin"]["at"]
    elif bad == "history":
        del rows[:8]
    elif bad == "missing":
        del raw["delay_learning"]
    else:
        del rows[16:]
    with pytest.raises(ValidationError):
        ScenarioRequest.model_validate(raw)


def test_paired_plans_preserve_slots_and_reconcile_each_path_across_horizons() -> None:
    req = ScenarioRequest.model_validate(packet())
    weights, model = heads(), graph()
    tape = common_tape(req, weights)
    longer = eight_hours(req)
    extended = common_tape(longer, weights)
    b = req.departure_bookings[0]
    assert tape.census.delays
    draws = tape.census.delays.pending
    handoff = tape.census.handoffs[b.stay_id]
    transport, smr = (draws[b.stay_id, k].draws for k in ("transport", "smr"))
    previous = None
    for offers, wait in [
        ((), np.maximum(95, np.maximum(transport, smr))),
        (("transport",), np.maximum(95, smr)),
        (("transport", "smr"), np.full(req.samples, 60)),
    ]:
        steps = tape.census.booked_steps(req, b, offers)
        np.testing.assert_array_equal(
            steps, np.searchsorted(tape.census.grid, wait + handoff, side="right")
        )
        if previous is not None:
            assert (steps <= previous).all()
        previous = steps
        path = simulate(req, model, (), weights, tape, departure_offer_ids=offers)
        check_conservation(req, path)
        tail = simulate(longer, model, (), weights, extended, departure_offer_ids=offers)
        np.testing.assert_allclose(path, tail[: len(path)], rtol=1e-6, atol=1e-6)
        row = stay_forecasts(req, np.asarray(weights["stay"]), accepted=offers, draws=tape.census)[
            0
        ]
        assert row["exit_draws_by_step"] == [
            (steps == h).sum() for h in range(len(path) - req.steps, len(path))
        ]
        assert row["probability_still_present"] == 1
        assert row["remaining_p10_p50_p90_hours"][1] >= 40 / 60 - 1e-9
    assert row["departure_basis"] == "dedicated_slots_and_handoff"
    assert row["remaining_p10_p50_p90_hours"][1] == pytest.approx(40 / 60)


def test_gap_conditions_on_presence_and_mixture_matches_independent_integration() -> None:
    raw = packet()
    b = raw["departure_bookings"][0]
    b["offers"] = []
    raw["plans"] = []
    b["transport_at"]["earliest_at"] = b["ready_at"]
    b["smr_at"] = b["ready_at"] + timedelta(minutes=10)  # guaranteed, never resampled
    del raw["delay_learning"]["history"][8:16]
    req = ScenarioRequest.model_validate(raw)
    model = learn(req)
    assert model
    row = stay_forecasts(req, np.asarray(heads()["stay"]))[0]
    # Independent continuous Monte Carlo oracle for the mixed booked/pending law.
    rng = np.random.default_rng(3342)
    law = model.laws["transport"]
    scale, k = law.scale_minutes, law.shape
    residual = scale * ((25 / scale) ** k + rng.exponential(size=300000)) ** (1 / k) - 25
    exits = np.maximum(10, residual) + rng.exponential(15 / np.log(2), size=len(residual))
    survivors = exits[exits >= 35] - 35
    assert 0 < len(survivors) < len(exits)
    assert row["probability_still_present"] == pytest.approx(len(survivors) / len(exits), abs=0.004)
    assert row["remaining_p10_p50_p90_hours"] == pytest.approx(
        np.quantile(survivors, [0.1, 0.5, 0.9]) / 60, abs=0.02
    )
    assert row["exit_within_horizon"] == pytest.approx(np.mean(survivors < 240), abs=0.003)


def test_cleaning_uses_service_age_and_keeps_confirmed_eta() -> None:
    req = ScenarioRequest.model_validate(packet())
    snapshot = req.bed_turnover
    model = learn(req)
    assert snapshot and model
    law = model.laws["cleaning"]
    units = tuple(w.id for w in req.origin.wards)
    job = next(j for j in snapshot.jobs if j.started_at)
    assert job.started_at
    age = (snapshot.observed_at - job.started_at).total_seconds() / 60
    queue = CleaningQueue(snapshot, units, law=law)
    u = uniform(0, 0, "cleaning", job.unit_id, job.bed_id)
    assert queue.active[0][0] == pytest.approx(float(law.remaining(age, u)))
    eta = snapshot.observed_at + timedelta(minutes=45)
    confirmed = job.model_copy(update={"expected_ready_at": eta})
    fixed = snapshot.model_copy(update={"jobs": (confirmed,)})
    for sample in range(4):
        q = CleaningQueue(fixed, units, law=law, sample=sample)
        q.advance(44, np.zeros(len(units)), None, (0, 0))
        assert q.blocked.sum() == 1
        q.advance(45, np.zeros(len(units)), None, (0, 0))
        assert q.blocked.sum() == 0


def test_replay_refits_from_new_receipts_and_archives_without_live_promotion(
    tmp_path: Path,
) -> None:
    req = ScenarioRequest.model_validate(packet())
    body = req.model_dump(mode="json")
    with TestClient(create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "db")) as c:
        live = c.post(API, json=body)
        assert live.status_code == 422 and "replay only" in live.text
        first = c.post(API + "/replay", json=body)
        assert first.status_code == 200, first.text
        result = first.json()
        assert result["reference_key"] is None
        report = result["delay_learning"]
        assert report["resources"]["transport"]["right_censored"] == 2
        assert {r["resource"] for r in report["estimates_at_census"]} == {
            "transport",
            "smr",
            "cleaning",
        }
        assert c.post(API + "/replay", json=body).json() == result
        body["delay_learning"]["history"][7]["status"] = "completed"
        updated = c.post(API + "/replay", json=body).json()
        assert updated["bundle_id"] != result["bundle_id"]
        assert updated["graph_sha256"] == result["graph_sha256"]
        assert updated["stays"][0] != result["stays"][0]
        assert c.get(API + "/" + result["forecast_id"]).json() == result


def test_queued_service_starts_at_dispatch_and_stays_paired_when_priority_changes() -> None:
    req = ScenarioRequest.model_validate(packet())
    snapshot = req.bed_turnover
    model = learn(req)
    assert snapshot and model
    law = model.laws["cleaning"]
    units = tuple(w.id for w in req.origin.wards)
    jobs = tuple(
        next(j for j in snapshot.jobs if j.unit_id == u and j.started_at is None) for u in units
    )
    census = snapshot.model_copy(update={"teams": 1, "jobs": jobs})
    expected = [
        float(law.remaining(0, uniform(0, 0, "cleaning", j.unit_id, j.bed_id))) for j in jobs
    ]
    for first in (0, 1):
        queue = CleaningQueue(census, units, law=law)
        zeros = np.zeros(len(units))
        queue.advance(expected[first] / 2, zeros, first, (0, 1))
        assert queue.active == [(expected[first], first)]
        queue.advance(expected[first] + expected[1 - first] / 2, zeros, first, (0, 1))
        assert queue.active == [(sum(expected), 1 - first)]
        assert queue.blocked.sum() == 1


def test_display_respects_earliest_slot_and_long_elapsed_time_is_flagged() -> None:
    raw = packet()
    booking = raw["departure_bookings"][0]
    booking["transport_at"]["earliest_at"] = booking["ready_at"] + timedelta(hours=12)
    req = ScenarioRequest.model_validate(raw)
    model = learn(req)
    assert model
    row = next(x for x in model.report["estimates_at_census"] if x["resource"] == "transport")
    assert row["remaining_p10_p50_p90_minutes"] == [720, 720, 720]
    assert row["extrapolates"]
    assert "delay_learning" not in next(shifts(2146)).model_dump(mode="json")


def test_graph_path_is_paired_within_a_request_and_distinct_for_nursing_moves() -> None:
    raw = packet()
    nursing = next(p for p in next(shifts(2146)).plans if p.id == "nurse")
    raw["plans"].extend(
        [
            nursing.model_dump(),
            {**nursing.model_dump(), "id": "joint", "departure_offer_ids": ["transport"]},
        ]
    )
    raw["flow_readout"] = "full_state"
    req = ScenarioRequest.model_validate(raw)
    model = graph()
    with patch.object(scenarios, "latent_path", wraps=scenarios.latent_path) as paths:
        for iteration in (1, 2):
            scenarios.explore(req, model, 0)
            assert paths.call_count == 2 * iteration
            assert {call.args[2] for call in paths.call_args_list} == {(), nursing.moves}
