"""Freeze the issued prediction and score independently observed, dated exposures."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_integrated_dynamics import HOUR, ORIGIN, request_body

from hospitalos.operational.dynamics_service import DynamicsRequest, assess_dynamics
from hospitalos.operational.event_forecasts import EventRecord
from hospitalos.operational.network_dynamics import StaffingPlan
from hospitalos.operational.observation_journal import (
    ClockRegression,
    DeficitReceipt,
    EventReceipt,
    ExecutionReceipt,
    ObservationJournal,
)
from services.api.hybrid_app import create_app


def freeze(journal: ObservationJournal, body: dict[str, Any], now: datetime = ORIGIN) -> str:
    request = DynamicsRequest.model_validate(body)
    result = assess_dynamics(request)
    return journal.record(request, result, now).episode_id


def deficit(
    unit: str, n: float, start: datetime = ORIGIN, end: datetime = ORIGIN + HOUR
) -> DeficitReceipt:
    return DeficitReceipt(
        hospital_id="test",
        source="audit",
        start=start,
        end=end,
        available_at=end,
        complete_window=True,
        unit_id=unit,
        uncovered_minutes={"IDE": n, "AS": 0.0},
    )


def execution(end: datetime = ORIGIN + HOUR) -> ExecutionReceipt:
    return ExecutionReceipt(
        hospital_id="test",
        source="audit",
        start=ORIGIN,
        end=end,
        available_at=end,
        complete_window=True,
        plan=StaffingPlan(plan_id="no_op"),
    )


def hourly(qid: str, n: float = 4.0) -> EventReceipt:
    sample = EventRecord(
        sample_id="meter",
        unit_id="B",
        hospital_id="test",
        target="arrivals",
        value=n,
        start=ORIGIN,
        end=ORIGIN + HOUR,
        available_at=ORIGIN + HOUR,
    )
    return EventReceipt(query_id=qid, source="meter", sample=sample)


def two_hours() -> dict[str, Any]:
    body = request_body()
    body["hybrid"]["horizon_minutes"] = 120
    for ward in body["wards"]:
        for o in ward["observations"]:
            if "end" in o["value"]:
                o["value"]["end"] = (ORIGIN + 2 * HOUR).isoformat()
    origin = body["staffing"]["origin"]
    origin["hours"] = 2
    origin["mobiles"][0]["end_hour"] = 2
    body["staffing"]["plans"][0]["moves"][0]["end_hour"] = 2
    for u in origin["units"]:
        u["minimum_staff"]["IDE"] = [0, 0]
    extra = []
    for s in body["history"]:
        start = datetime.fromisoformat(s["start"]) + HOUR
        value = (
            30
            if s["target"] == "workload" and s["unit_id"] == "B" and s["value"] == 60
            else s["value"]
        )
        extra.append(
            {
                **s,
                "sample_id": s["sample_id"] + "-later",
                "value": value,
                "start": start,
                "end": start + HOUR,
                "available_at": start + HOUR,
            }
        )
    body["history"] += extra
    return body


def test_http_reopen_and_idempotent_concurrent_writes(tmp_path: Path) -> None:
    path = tmp_path / "journal.sqlite"
    first = ObservationJournal(path)
    second = ObservationJournal(path)
    assert first.journal_id == second.journal_id
    clock = [ORIGIN]
    with TestClient(create_app(observation_journal=first, clock=lambda: clock[0])) as client:
        body = request_body()
        response = client.post("/hybrid/dynamics/shadow", json=body)
        assert response.status_code == 200, response.text
        eid = response.headers["X-HospitalOS-Observation-Id"]
        view = second.view(eid, clock[0])
        assert view.episode.selected_plan_id == "lend"
        assert view.summary.mode == "prospective"
        r = hourly(view.episode.forecasts[0].query_id)
        clock[0] += HOUR
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(
                    lambda j: j.observe(eid, r, clock[0]).summary.receipt_count, [first, second] * 4
                )
            )
        assert set(results) == {1}
        assert client.get("/hybrid/dynamics/observations").json()[0]["receipt_count"] == 1
        assert second.view(eid, ORIGIN).summary.receipt_count == 0
        assert (
            client.get(
                f"/hybrid/dynamics/observations/{eid}",
                params={"as_of": (clock[0] + HOUR).isoformat()},
            ).status_code
            == 422
        )
    first.close()
    second.close()
    restored = ObservationJournal(path)
    assert restored.view(eid, clock[0]).forecasts[0].absolute_error == 2
    assert restored.journal_id == first.journal_id
    restored.close()


def test_corrections_withdrawal_and_existing_frozen_origin(tmp_path: Path) -> None:
    journal = ObservationJournal(tmp_path / "journal")
    body = request_body()
    eid = freeze(journal, body)
    before = journal.view(eid, ORIGIN)
    source = body["history"][0]
    body["history"].append(
        {**source, "revision": 2, "available_at": (ORIGIN + HOUR).isoformat(), "value": 999}
    )
    assert freeze(journal, body) == eid
    body["hybrid"]["seed"] = 929
    assert freeze(journal, body) != eid
    r = hourly(before.episode.forecasts[0].query_id)
    end = ORIGIN + HOUR
    assert journal.observe(eid, r, end).forecasts[0].brier_score == 1
    revised = r.model_copy(
        update={"sample": r.sample.model_copy(update={"value": 2.0, "revision": 2})}
    )
    with pytest.raises(ValueError, match="identity"):
        journal.observe(eid, revised.model_copy(update={"source": "other"}), end)
    journal.observe(eid, revised, end + HOUR)
    assert journal.view(eid, end).forecasts[0].observed_value == 4
    assert journal.view(eid, end + HOUR).forecasts[0].absolute_error == 0
    retired = r.model_copy(
        update={
            "sample": r.sample.model_copy(update={"value": None, "withdrawn": True, "revision": 3})
        }
    )
    assert journal.observe(eid, retired, end + 2 * HOUR).forecasts[0].status == "withdrawn"
    assert journal.view(eid, end + HOUR).episode == before.episode
    journal.close()


def test_only_the_observed_plan_and_full_joint_measurement_are_compared(tmp_path: Path) -> None:
    j = ObservationJournal(tmp_path / "journal")
    eid = freeze(j, request_body())
    end = ORIGIN + HOUR
    j.observe(eid, deficit("A", 10), end)
    assert j.observe(eid, execution(), end).network.status == "awaiting_deficits"
    view = j.observe(eid, deficit("B", 45), end)
    assert view.episode.selected_plan_id == "lend" and view.network.executed_plan_id == "no_op"
    assert (
        view.network.predicted_minutes,
        view.network.observed_minutes,
        view.network.absolute_error,
    ) == (60.0, 55.0, 5.0)
    assert "gain" not in view.network.model_dump()
    altered = execution().model_copy(update={"revision": 2, "plan": StaffingPlan(plan_id="lend")})
    assert j.observe(eid, altered, end).network.status == "unmatched_execution"
    with pytest.raises(ValueError, match="hospital"):
        j.observe(eid, execution().model_copy(update={"hospital_id": "foreign"}), end)
    with pytest.raises(ValueError, match="future"):
        j.observe(eid, execution(), ORIGIN)
    j.close()


def test_after_origin_use_only_future_complete_hours_without_prorating(tmp_path: Path) -> None:
    j = ObservationJournal(tmp_path / "journal")
    end = ORIGIN + 2 * HOUR
    eid = freeze(j, two_hours(), ORIGIN + timedelta(milliseconds=10))
    j.observe(eid, execution(end), end)
    j.observe(eid, deficit("A", 8, end=end), end)
    assert j.observe(eid, deficit("B", 55, end=end), end).network.status == "awaiting_deficits"
    for u, v in (("A", 4.0), ("B", 24.0)):
        result = j.observe(eid, deficit(u, v, start=ORIGIN + HOUR, end=end), end)
    score = result.network
    assert score.basis == "post_freeze_full_hours" and score.window_start == ORIGIN + HOUR
    assert score.window_end == end
    assert (score.predicted_minutes, score.observed_minutes, score.absolute_error) == (
        30.0,
        28.0,
        2.0,
    )
    with pytest.raises(ValueError, match="window"):
        j.observe(eid, deficit("A", 4, start=ORIGIN + HOUR / 2, end=end), end)
    j.close()


def test_origin_captured_after_last_hour_has_no_prospective_network_error(tmp_path: Path) -> None:
    j = ObservationJournal(tmp_path / "journal")
    end = ORIGIN + HOUR
    eid = freeze(j, request_body(), end)
    j.observe(eid, execution(), end)
    j.observe(eid, deficit("A", 6), end)
    result = j.observe(eid, deficit("B", 14), end)
    assert result.network.observed_minutes == 20
    assert result.network.status == "retrospective" and result.network.absolute_error is None
    assert result.summary.mode == "retrospective"
    qid = result.episode.forecasts[0].query_id
    score = j.observe(eid, hourly(qid), end).forecasts[0]
    assert score.status == "retrospective" and score.brier_score is None
    j.close()


def test_censored_duration_uses_exact_cleaning_identity_and_residual_clock(tmp_path: Path) -> None:
    body = request_body()
    body.pop("staffing")
    since = ORIGIN - timedelta(minutes=45)
    t = ORIGIN.isoformat()
    body["hybrid"]["events"][1]["fact"]["state"] = "dirty"
    obs = body["wards"][0]["observations"][0]
    obs["value"] = {"status": "dirty", "cleaning_hours": {"support": [1], "weights": [1]}}
    obs["event_time"] = obs["available_at"] = since.isoformat()
    body["commitments"] = [
        {
            "hospital_id": "test",
            "commitment_id": "job",
            "effect_id": "wash",
            "version": 1,
            "source": "porter",
            "unit_id": "A",
            "resource_id": "bed-A",
            "kind": "cleaning",
            "status": "in_progress",
            "effect_state": "active",
            "requested_at": since.isoformat(),
            "started_at": since.isoformat(),
            "effective_from": since.isoformat(),
            "event_at": t,
            "available_at": t,
            "estimated_end": (ORIGIN + HOUR).isoformat(),
        }
    ]
    body["queries"] = [{"unit_id": "A", "target": "cleaning", "effect_id": "wash"}]
    for i, minutes in enumerate((50, 65, 85), start=1):
        start = since - timedelta(days=i)
        end = start + timedelta(minutes=minutes)
        body["history"].append(
            {
                "hospital_id": "test",
                "unit_id": "A",
                "target": "cleaning",
                "sample_id": f"old{i}",
                "start": start,
                "end": end,
                "available_at": end,
            }
        )
    j = ObservationJournal(tmp_path / "journal")
    eid = freeze(j, body)
    issued = j.view(eid, ORIGIN).episode.forecasts[0]
    follow = ORIGIN + timedelta(minutes=10)
    sample = EventRecord(
        sample_id="wash",
        hospital_id="test",
        unit_id="A",
        target="cleaning",
        start=since,
        end=follow,
        available_at=follow,
        observed=False,
    )
    r = EventReceipt(query_id=issued.query_id, source="porter", sample=sample)
    assert j.observe(eid, r, follow).forecasts[0].status == "censored"
    with pytest.raises(ValueError, match="process"):
        j.observe(
            eid,
            r.model_copy(update={"sample": sample.model_copy(update={"sample_id": "other"})}),
            follow,
        )
    done = ORIGIN + timedelta(minutes=35)
    completed = sample.model_copy(
        update={"observed": True, "end": done, "available_at": done, "revision": 2}
    )
    score = j.observe(eid, r.model_copy(update={"sample": completed}), done).forecasts[0]
    assert score.observed_value == 35
    assert score.absolute_error == pytest.approx(35 - (5 + 20 + 40) / 3)
    assert score.brier_score == pytest.approx((2 / 3) ** 2)
    j.close()


def test_server_clock_cannot_backdate_new_outcome_or_new_origin(tmp_path: Path) -> None:
    j = ObservationJournal(tmp_path / "clock.sqlite")
    eid = freeze(j, request_body())
    first = deficit("A", 0)
    j.observe(eid, first, ORIGIN + 2 * HOUR)
    with pytest.raises(ClockRegression, match="backwards"):
        j.observe(eid, deficit("B", 10), ORIGIN + HOUR)
    body = request_body()
    body["hybrid"]["seed"] = 125
    with pytest.raises(ClockRegression, match="backwards"):
        freeze(j, body, ORIGIN + HOUR)
    with TestClient(create_app(observation_journal=j, clock=lambda: ORIGIN + HOUR)) as client:
        route = f"/hybrid/dynamics/observations/{eid}/receipts"
        assert client.post(route, json=deficit("B", 10).model_dump(mode="json")).status_code == 503
    assert len(j.list_episodes(ORIGIN + HOUR)) == 1
    assert j.view(eid, ORIGIN + HOUR).summary.receipt_count == 0
    j.close()


def test_placement_law_and_issued_predictions_survive_a_replay(tmp_path: Path) -> None:
    from test_integrated_dynamics import add_native_fact, ward_observation

    body = two_hours()
    body.pop("staffing")
    add_native_fact(
        body,
        {
            "kind": "patient",
            "id": "q",
            "status": "waiting",
            "compatible_units": ["B"],
            "waiting_since": ORIGIN.isoformat(),
        },
    )
    body["wards"][1]["observations"].append(
        ward_observation(
            "B",
            "admission_request",
            "q",
            {
                "expected_arrival": ORIGIN.isoformat(),
                "arrival_delay": {"support": [0], "weights": [1]},
                "care": [],
                "admission_task_minutes": 0,
            },
        )
    )
    body["placement"] = {
        "available_at": ORIGIN.isoformat(),
        "source": "local-calibration",
        "wards": [
            {"unit_id": "B", "delay_minutes": {"support": [0], "weights": [1]}, "parallel_slots": 1}
        ],
    }
    journal = ObservationJournal(tmp_path / "placement.sqlite")
    with TestClient(create_app(observation_journal=journal, clock=lambda: ORIGIN)) as client:

        def post() -> str:
            response = client.post(
                "/hybrid/dynamics/shadow",
                json=DynamicsRequest.model_validate(body).model_dump(mode="json"),
            )
            assert response.status_code == 200, response.text
            return str(response.headers["X-HospitalOS-Observation-Id"])

        first = post()
        assert post() == first
        body["placement"]["wards"][0]["delay_minutes"]["support"] = [60]
        second = post()
        assert second != first
        early = journal.view(first, ORIGIN).episode
        later = journal.view(second, ORIGIN).episode
        assert early.origin_fingerprint == later.origin_fingerprint
        assert early.inputs_fingerprint != later.inputs_fingerprint
        assert early.staffing_no_op[1].placement[0].admission_cdf == (1.0, 1.0)
        assert later.staffing_no_op[1].placement[0].admission_cdf == (0.0, 1.0)
        body["placement"]["available_at"] = (ORIGIN + HOUR).isoformat()
        assert (
            client.post(
                "/hybrid/dynamics/shadow",
                json=DynamicsRequest.model_validate(body).model_dump(mode="json"),
            ).status_code
            == 422
        )
    journal.close()
