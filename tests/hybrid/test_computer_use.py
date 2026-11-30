from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.computer_use_routes import register_computer_use_routes
from services.cu_sandbox.controller import Decision, Qwen27B, Snapshot, execute
from services.cu_sandbox.ledger import Ledger, Refused


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 8, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def archive(site: str, episode: str = "forecast-1") -> dict[str, object]:
    issued = datetime(2026, 12, 1, 8, tzinfo=UTC)
    return {
        "hospital_id": site,
        "forecast_id": episode,
        "bundle_id": "bundle-1",
        "input_sha256": "a" * 64,
        "mode": "live",
        "flow_readout": "legacy_work_only",
        "recommendation_status": "ready",
        "selected_plan": "shift-change",
        "issued_at": issued.isoformat(),
        "observed_at": issued.isoformat(),
        "decision_at": issued.isoformat(),
        "graph_available_at": issued.isoformat(),
        "delivered_at": issued.isoformat(),
        "knowledge_at": issued.isoformat(),
        "observations_available_at": issued.isoformat(),
        "horizon_hours": 4,
        "shift_plan": {
            "recorded_at": issued.isoformat(),
            "samples": 32,
            "status": "change_supported",
            "planned_unit_id": "U0",
            "alternative_unit_id": "U1",
            "start_at": (issued + timedelta(hours=1)).isoformat(),
            "end_at": (issued + timedelta(hours=3)).isoformat(),
            "live_record": {"id": "point-1"},
            "nominal": {
                "supports_change": True,
                "gain_patient_minutes": 5.0,
                "gain_lower_95": 2.0,
                "unit_wait_effects": {u: {"requires_review": False} for u in ("U0", "U1")},
            },
        },
        "plans": [
            {"id": "no_op", "executable_at_issue": True, "available_to_recommend": True},
            {
                "id": "shift-change",
                "available_to_recommend": True,
                "executable_at_issue": True,
                "requires_unit_review": False,
                "benefit_unconfirmed": False,
                "verification": {"samples": 32, "gain_vs_no_op": 5.0, "gain_lower_95": 2.0},
                "cleaning_priority": {"unit_id": "U1", "start_min": 60, "end_min": 180},
            },
        ],
    }


def prepared(tmp_path: Path) -> tuple[Ledger, Clock, UUID]:
    clock = Clock()
    ledger = Ledger(tmp_path / "cu.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    ledger.publish(key, archive(f"cu-demo-{key}"))
    return ledger, clock, key


def test_approval_is_digest_bound_idempotent_and_time_bounded(tmp_path: Path) -> None:
    ledger, clock, _ = prepared(tmp_path)
    task = ledger.view("forecast-1")
    with pytest.raises(Refused, match="correspond"):
        ledger.approve("forecast-1", "0" * 64)
    ledger.approve("forecast-1", task["digest"])
    ledger.approve("forecast-1", task["digest"])
    assert ledger.view("forecast-1")["phase"] == "approved"
    token = ledger.claim("forecast-1")
    assert token and ledger.claim("forecast-1") is None
    with pytest.raises(Refused, match="contrôle"):
        ledger.desk_write("forecast-1", token, "U0")
    receipt = ledger.desk_write("forecast-1", token, "U1")
    assert ledger.desk_write("forecast-1", token, "U1") == receipt
    ledger.verify("forecast-1", token, receipt)
    assert ledger.view("forecast-1")["phase"] == "verified"

    late = Ledger(tmp_path / "late.sqlite", clock)
    key = uuid4()
    late.exercise(key)
    late.publish(key, archive(f"cu-demo-{key}", "late"))
    clock.now += timedelta(hours=2)
    with pytest.raises(Refused, match="créneau"):
        late.approve("late", late.view("late")["digest"])


def test_archive_policy_withholds_real_sites_and_unverified_plans(tmp_path: Path) -> None:
    clock = Clock()
    ledger = Ledger(tmp_path / "cu.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    with pytest.raises(Refused, match="autre site"):
        ledger.publish(key, archive("REAL-HOSPITAL"))
    assert ledger.exercise(key)[1] is None

    other = Ledger(tmp_path / "other.sqlite", clock)
    key = uuid4()
    other.exercise(key)
    body = archive(f"cu-demo-{key}")
    body["selected_plan"] = "no_op"
    task = other.publish(key, body)
    assert task["phase"] == "withheld"


def test_native_h4_expires_on_census_even_if_window_is_later(tmp_path: Path) -> None:
    clock = Clock()
    ledger = Ledger(tmp_path / "census.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    body = archive(f"cu-demo-{key}")
    body["observed_at"] = (clock.now - timedelta(minutes=29)).isoformat()
    task = ledger.publish(key, body)
    assert task["can_approve"]
    ledger.approve("forecast-1", task["digest"])
    lease = ledger.claim("forecast-1")
    assert lease
    clock.now += timedelta(minutes=1)
    with pytest.raises(Refused):
        ledger.desk_write("forecast-1", lease, "U1")
    assert ledger.view("forecast-1")["receipt"] is None
    assert (
        ledger.replay_comparison("forecast-1", lambda _: body)["decision_sha256"]
        == task["decision_sha256"]
    )


@pytest.mark.parametrize(
    "stage,expected",
    [("before", "not_written"), ("sent", "indeterminate"), ("written", "unverified_write")],
)
def test_operator_retry_before_sweep_preserves_expired_attempt(
    tmp_path: Path, stage: str, expected: str
) -> None:
    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    token = ledger.claim(ep)
    assert token
    if stage != "before":
        ledger.submitting(ep, token)
    if stage == "written":
        ledger.desk_write(ep, token, "U1")
    clock.now += timedelta(seconds=91)
    if stage == "sent":
        with pytest.raises(Refused, match="incertain"):
            ledger.approve(ep, seal)
    else:
        ledger.approve(ep, seal)
    assert [r["status"] for r in ledger.view(ep)["attempts"]] == [expected]
    ledger.approved()
    assert [r["status"] for r in ledger.view(ep)["attempts"]] == [expected]


class ExactPlanner:
    def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
        return Decision(expected, snapshot.sha256, 1.0)


class WrongPlanner:
    def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
        return Decision(snapshot.controls[0], snapshot.sha256, 1.0)


class Desk:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.episode = ""
        self.token = ""
        self.selected = ""
        self.closed = False

    def open(self, episode: str, token: str) -> None:
        self.episode, self.token = episode, token

    def snapshot(self) -> Snapshot:
        controls = (
            ("priority-U0", "priority-U1")
            if not self.selected
            else (
                "priority-U0",
                "priority-U1",
                "submit",
            )
        )
        return Snapshot(("screen:" + self.selected).encode(), controls)

    def click(self, target: str) -> None:
        if target.startswith("priority-"):
            self.selected = target.removeprefix("priority-")
        elif target == "submit":
            self.ledger.desk_write(self.episode, self.token, self.selected)

    def receipt(self) -> dict[str, Any] | None:
        return self.ledger.readback(self.episode, self.token)

    def close(self) -> None:
        self.closed = True


def test_qwen_loop_can_only_click_the_approved_sequence(tmp_path: Path) -> None:
    ledger, _, _ = prepared(tmp_path)
    task = ledger.view("forecast-1")
    ledger.approve("forecast-1", task["digest"])
    desk = Desk(ledger)
    execute(ledger, "forecast-1", ExactPlanner(), desk)
    result = ledger.view("forecast-1")
    assert desk.closed and result["phase"] == "verified"
    assert result["receipt"]["unit"] == "U1"
    assert [row["event"] for row in result["events"]] == [
        "proposed",
        "human_approved",
        "worker_claimed",
        "submit_dispatched",
        "desk_registered",
        "independent_readback",
    ]

    second = Ledger(tmp_path / "review.sqlite", Clock())
    key = uuid4()
    second.exercise(key)
    second.publish(key, archive(f"cu-demo-{key}", "forecast-2"))
    task = second.view("forecast-2")
    second.approve("forecast-2", task["digest"])
    with pytest.raises(Refused, match="requiert"):
        execute(second, "forecast-2", WrongPlanner(), Desk(second))
    assert second.view("forecast-2")["phase"] == "review"
    assert second.view("forecast-2")["attempts"][-1]["status"] == "not_written"


def test_unacknowledged_submit_is_never_reclicked(tmp_path: Path) -> None:
    ledger, _, _ = prepared(tmp_path)
    task = ledger.view("forecast-1")

    class LostConnection(Desk):
        def click(self, target: str) -> None:
            if target == "submit":
                raise TimeoutError
            super().click(target)

    ledger.approve("forecast-1", task["digest"])
    with pytest.raises(TimeoutError):
        execute(ledger, "forecast-1", ExactPlanner(), LostConnection(ledger))
    result = ledger.view("forecast-1")
    assert result["attempts"][-1]["status"] == "indeterminate"
    assert result["receipt"] is None and not result["can_approve"]
    with pytest.raises(Refused, match="incertain"):
        ledger.approve("forecast-1", task["digest"])


def test_routes_are_opt_in_and_desk_requires_worker_lease(tmp_path: Path) -> None:
    clock = Clock()
    bodies: dict[str, dict[str, object]] = {}
    app = FastAPI()
    register_computer_use_routes(
        app,
        clock,
        tmp_path / "api.sqlite",
        lambda forecast_id: bodies.get(forecast_id),
    )
    client = TestClient(app)
    exercise = client.post("/hybrid/cu/exercises").json()
    assert exercise["model"] == "Qwen/Qwen3.5-27B"
    bodies["forecast-1"] = archive(exercise["site"])
    operator = {"X-CU-Operator": exercise["operator_token"]}
    task = client.post(
        f"/hybrid/cu/exercises/{exercise['key']}/publish/forecast-1", headers=operator
    ).json()
    approved = client.post(
        "/hybrid/cu/tasks/forecast-1/approve", json={"digest": task["digest"]}, headers=operator
    )
    assert approved.status_code == 200 and approved.json()["phase"] == "approved"
    assert client.get("/hybrid/cu/desk/forecast-1").status_code == 404
    lease = Ledger(tmp_path / "api.sqlite", clock).claim("forecast-1")
    assert lease
    page = client.get("/hybrid/cu/desk/forecast-1", headers={"X-CU-Lease": lease})
    assert page.status_code == 200
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert "QWEN_API_KEY" not in page.text
    assert lease not in page.text and "location.hash" not in page.text
    foreign = client.post("/hybrid/cu/exercises").json()
    for path in ("/hybrid/cu/tasks/forecast-1", "/hybrid/cu/tasks/forecast-1/comparison-check"):
        for secret in ("", foreign["viewer_token"], exercise["operator_token"]):
            response = client.get(path, headers={"X-CU-Viewer": secret})
            assert response.status_code == 404 and response.json() == {
                "detail": "Passage indisponible."
            }
        response = client.get(path, headers={"X-CU-Viewer": exercise["viewer_token"]})
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert response.headers["vary"] == "X-CU-Viewer"
    clock.now += timedelta(days=8)
    assert (
        client.get(
            "/hybrid/cu/tasks/forecast-1", headers={"X-CU-Viewer": exercise["viewer_token"]}
        ).status_code
        == 404
    )
    refused = client.post(
        "/hybrid/cu/desk/forecast-1/write",
        headers={"X-CU-Lease": "not-a-worker-token"},
        json={"unit": "U1"},
    )
    assert refused.status_code == 409


def test_vision_boundary_and_strict_response_without_network() -> None:
    planner = Qwen27B("http://localhost:9000", "synthetic")
    intent = {"action": "open_surge_reception"}
    with pytest.raises(Refused, match="Aucune image"):
        planner.choose(Snapshot(b"not-a-desk", ("submit",)), intent, "submit")
    with pytest.raises(ValueError):
        Qwen27B("http://vision.example", "synthetic")
    raw: dict[str, Any] = {"target": "submit", "screen_sha256": "a" * 64, "confidence": 0.9}
    assert planner.parse(json.dumps(raw)) == Decision("submit", "a" * 64, 0.9)
    for change in (
        {"confidence": True},
        {"confidence": "1"},
        {"confidence": 1.1},
        {"extra": "click"},
        {"screen_sha256": "bad"},
    ):
        with pytest.raises(Refused):
            planner.parse(json.dumps(raw | change))
