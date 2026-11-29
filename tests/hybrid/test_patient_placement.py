"""Regression checks through the same shadow API that consumes the hourly forecasts."""

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_integrated_dynamics import (
    HOUR,
    ORIGIN,
    _post,
    add_native_fact,
    request_body,
    ward_observation,
)

from hospitalos.operational.placement import PlacementDelay
from services.api.hybrid_app import app


def _ward(delay: int) -> dict[str, Any]:
    body = request_body()
    body.pop("staffing")
    body["hybrid"]["horizon_minutes"] = 240
    for ward in body["wards"]:
        for row in ward["observations"]:
            if row["kind"] == "roster_coverage":
                row["value"]["end"] = (ORIGIN + 4 * HOUR).isoformat()
    body["placement"] = {
        "available_at": ORIGIN.isoformat(),
        "source": "test",
        "wards": [
            {
                "unit_id": "B",
                "delay_minutes": {"support": [delay], "weights": [1]},
                "parallel_slots": 1,
            }
        ],
    }
    return body


def _care() -> list[dict[str, Any]]:
    return [
        {"skill": skill, "day_minutes_per_hour": n, "night_minutes_per_hour": n}
        for skill, n in (("IDE", 30), ("AS", 10))
    ]


def _waiter(body: dict[str, Any], pid: str, priority: int) -> None:
    arrival = (ORIGIN - timedelta(minutes=10)).isoformat()
    add_native_fact(
        body,
        {
            "kind": "patient",
            "id": pid,
            "status": "waiting",
            "compatible_units": ["B"],
            "priority": priority,
            "waiting_since": arrival,
        },
    )
    body["wards"][1]["observations"].append(
        ward_observation(
            "B",
            "admission_request",
            pid,
            {
                "expected_arrival": arrival,
                "arrival_delay": {"support": [0], "weights": [1]},
                "care": _care(),
                "admission_task_minutes": 15,
            },
        )
    )


def _batch(body: dict[str, Any], minute: int) -> None:
    body["hybrid"]["future"] = {
        "declared_at": ORIGIN.isoformat(),
        "arrivals": [
            {
                "id": "urgent",
                "minute_options": [minute],
                "count_options": [1],
                "compatible_units": ["B"],
                "priority": 5,
            }
        ],
    }
    body["placement"]["future_care"] = [
        {"batch_id": "urgent", "care": _care(), "admission_task_minutes": 15},
    ]


@pytest.mark.parametrize(("arrival", "waiting_minutes"), [(60, 80 + 120 + 15), (239, 80)])
def test_later_arrival_cannot_take_an_in_transit_bed(arrival: int, waiting_minutes: int) -> None:
    body = _ward(61)
    _waiter(body, "low", 1)
    _batch(body, arrival)
    ward = _post(body)["staffing_no_op"][1]
    assert not ward["reasons"]
    assert ward["placement"] == [
        {
            "request_id": "low",
            "expected_capped_admission_hour": 2,
            "probability_admitted_by_last_grid_point": 1,
            "admission_cdf": [0, 0, 1, 1],
        }
    ]
    assert ward["metrics"]["uncovered_waiting_minutes"] == waiting_minutes
    assert ward["metrics"]["admissions_by_end"] == 1


def test_transport_release_priority_and_debt_at_horizon() -> None:
    body = _ward(120)
    _waiter(body, "a", 1)
    _waiter(body, "z", 4)
    add_native_fact(
        body,
        {
            "kind": "pool",
            "id": "porter",
            "resource": "transport",
            "unit_ids": ["B"],
            "available": 0,
        },
    )
    body["placement"]["wards"][0]["transport_pool_id"] = "porter"
    body["hybrid"]["future"] = {
        "declared_at": ORIGIN.isoformat(),
        "changes": [
            {
                "kind": "resource_change",
                "id": "release",
                "minute": 60,
                "resource": "transport",
                "target_id": "porter",
                "capacity": 1,
            }
        ],
    }
    ward = _post(body)["staffing_no_op"][1]
    assert not ward["reasons"]
    assert [(p["request_id"], p["expected_capped_admission_hour"]) for p in ward["placement"]] == [
        ("a", 4),
        ("z", 3),
    ]
    assert ward["metrics"]["uncovered_waiting_minutes"] == 40 * 7 + 15


@pytest.mark.parametrize("kind", ["gate", "capacity"])
def test_mid_transit_change_remains_visible_after_reopening(kind: str) -> None:
    body = _ward(120)
    _waiter(body, "patient", 1)
    changes = [
        {
            "kind": "bed_admissions",
            "id": str(t),
            "minute": t,
            "bed_id": "bed-B",
            "admissions_open": opened,
        }
        if kind == "gate"
        else {
            "kind": "resource_change",
            "id": str(t),
            "minute": t,
            "target_id": "B",
            "resource": "staffed_beds",
            "capacity": int(opened),
        }
        for t, opened in [(12, False), (45, True)]
    ]
    body["hybrid"]["future"] = {"declared_at": ORIGIN.isoformat(), "changes": changes}
    ward = _post(body)["staffing_no_op"][1]
    assert any(f"placement_{kind}_changed_in_transit" in r for r in ward["reasons"])
    assert ward["metrics"] is None
    assert not ward["placement"]


def test_probability_weights_preserve_paired_draws_under_reordering() -> None:
    first = PlacementDelay(support=(0, 60, 120), weights=(0.125, 0.375, 0.5))
    equivalent = PlacementDelay(support=(120, 0, 60), weights=(4, 1, 3))
    result = [first.sample(i, "pt") for i in range(100)]
    assert set(result) == {0, 60, 120}
    assert result == [equivalent.sample(i, "pt") for i in range(100)]
    with pytest.raises(ValidationError):
        PlacementDelay(support=(0, 120), weights=(0.2, float("nan")))


def test_extrapolation_of_restricted_placement_law_is_rejected_before_scoring() -> None:
    body = _ward(240)
    body["placement"]["wards"][0]["delay_minutes"]["valid_horizon_minutes"] = 240
    _waiter(body, "p", 1)
    assert not _post(body)["staffing_no_op"][1]["reasons"]
    body["hybrid"]["horizon_minutes"] = 300
    with TestClient(app) as client:
        response = client.post("/hybrid/dynamics/shadow", json=body)
    assert response.status_code == 422
    assert "exceeds the calibrated horizon" in response.text
