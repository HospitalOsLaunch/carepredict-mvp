from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.computer_use_routes import register_computer_use_routes
from services.cu_research.desk import Desk as DirectoryDesk
from services.cu_research.desk import Observation
from services.cu_research.planner import View
from services.cu_sandbox.controller import Decision, Qwen27B, Snapshot, WorkerMemory, execute
from services.cu_sandbox.ledger import Ledger, Refused
from services.cu_sandbox.portal import DIRECTORY, HOME, catalog
from services.cu_sandbox.reference import SqliteReference, create, record
from services.cu_sandbox.worker import PlaywrightDesk
from services.cu_sandbox.workflows import CASES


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
        "unit_ids": ["U0", "U1"],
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


def desk_ledger(path: Path, clock: Clock) -> tuple[Ledger, Path]:
    """A desk-side ledger with its live H4 store (the worker queue has none)."""
    store = create(path.with_suffix(".h4.sqlite"))
    return Ledger(path, clock, SqliteReference(store)), store


def prepared(tmp_path: Path) -> tuple[Ledger, Clock, UUID]:
    clock = Clock()
    ledger, store = desk_ledger(tmp_path / "cu.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    ledger.publish(key, record(store, archive(f"cu-demo-{key}")))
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

    late, store = desk_ledger(tmp_path / "late.sqlite", clock)
    key = uuid4()
    late.exercise(key)
    late.publish(key, record(store, archive(f"cu-demo-{key}", "late")))
    clock.now += timedelta(hours=2)
    with pytest.raises(Refused, match="créneau"):
        late.approve("late", late.view("late")["digest"])


def test_unlinked_inflight_dispatch_stays_indeterminate_at_upgrade(tmp_path: Path) -> None:
    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    ledger.approve(ep, ledger.view(ep)["digest"])
    lease = ledger.claim(ep)
    assert lease
    ledger.submitting(ep, lease)
    with ledger.tx() as db:
        # Older ledgers persisted submit_dispatched but no per-dispatch proof table.
        db.execute("DROP TABLE cu_dispatch_proofs")
    upgraded = Ledger(ledger.path, clock, ledger.reference)
    with pytest.raises(Refused, match="incertain"):
        upgraded.desk_write(ep, lease, "U1")
    clock.now += timedelta(minutes=2)
    assert not upgraded.approved()
    view = upgraded.view(ep)
    assert view["receipt"] is None
    assert [r["status"] for r in view["attempts"]] == ["indeterminate"]
    assert "desk_confirmed_no_write" not in [e["event"] for e in view["events"]]


def test_old_approved_readback_losing_its_receipt_is_never_not_written(tmp_path: Path) -> None:
    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    ledger.approve(ep, ledger.view(ep)["digest"])
    lease = ledger.claim(ep)
    assert lease
    ledger.desk_write(ep, lease, "U1")
    ledger.hold(ep, lease, "relecture interrompue", "readback")
    with ledger.tx() as db:
        # Legacy queued readback used 'approved'. Simulate an incomplete restore:
        # the registration and journal survive, the receipt does not.
        db.execute("UPDATE tasks SET phase='approved' WHERE episode=?", (ep,))
        db.execute("DELETE FROM desk_orders WHERE episode=?", (ep,))
    clock.now += timedelta(hours=2)
    assert ledger.claim(ep) is None
    view = ledger.view(ep)
    assert view["attempts"][-1]["status"] == "indeterminate"
    assert not view["can_approve"] and not view["can_resume_readback"]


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
    ledger, store = desk_ledger(tmp_path / "census.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    body = archive(f"cu-demo-{key}")
    body["observed_at"] = (clock.now - timedelta(minutes=29)).isoformat()
    task = ledger.publish(key, record(store, body))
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

    def reference(self) -> None:
        self.ledger.reference_check(self.episode, self.token)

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

    second, store = desk_ledger(tmp_path / "review.sqlite", Clock())
    key = uuid4()
    second.exercise(key)
    second.publish(key, record(store, archive(f"cu-demo-{key}", "forecast-2")))
    task = second.view("forecast-2")
    second.approve("forecast-2", task["digest"])
    with pytest.raises(Refused, match="requiert"):
        execute(second, "forecast-2", WrongPlanner(), Desk(second))
    assert second.view("forecast-2")["phase"] == "review"
    assert second.view("forecast-2")["attempts"][-1]["status"] == "not_written"


@pytest.fixture
def cleaning_workstation(tmp_path: Path) -> Iterator[tuple[Ledger, str]]:
    if os.getenv("HOSPITALOS_CU_BROWSER_TEST") != "1":
        pytest.skip("requires Chromium")
    ledger, clock, _ = prepared(tmp_path)
    app = FastAPI()
    register_computer_use_routes(app, clock, ledger.path, lambda _: None, ledger.reference)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            yield ledger, f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)


def test_wrong_first_link_allows_reapproval_and_one_verified_cleaning_order(
    cleaning_workstation: tuple[Ledger, str],
) -> None:
    class WrongTurn(ExactPlanner):
        def navigate(self, view: View, memory: WorkerMemory) -> str:
            if view.title == HOME:
                return CASES["publish_relief_mission"].title
            return HOME

    ledger, origin = cleaning_workstation
    worker = Ledger(ledger.path, ledger.clock)
    ep = "forecast-1"
    approved = ledger.view(ep)["digest"]
    binary = os.getenv("CU_TEST_CHROMIUM")
    ledger.approve(ep, approved)
    with pytest.raises(Refused):
        execute(worker, ep, WrongTurn(), PlaywrightDesk(origin, executable_path=binary))
    failed = ledger.view(ep)
    assert failed["phase"] == "review" and failed["receipt"] is None
    assert failed["attempts"][-1]["status"] == "not_written"
    assert not {"navigation_step", "submit_dispatched"} & {e["event"] for e in failed["events"]}

    ledger.approve(ep, approved)
    execute(worker, ep, ExactPlanner(), PlaywrightDesk(origin, executable_path=binary))
    done = ledger.view(ep)
    assert done["phase"] == "verified"
    assert done["receipt"]["unit"] == "U1" and done["receipt"]["digest"] == approved
    events = [e["event"] for e in done["events"]]
    assert events.count("human_approved") == 2
    assert events.count("submit_dispatched") == events.count("desk_registered") == 1
    assert events.count("independent_readback") == 1


def test_resume_rechecks_the_earlier_source_even_when_the_current_page_is_stable(
    cleaning_workstation: tuple[Ledger, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, origin = cleaning_workstation
    worker = Ledger(ledger.path, ledger.clock)
    ep = "forecast-1"
    task = ledger.view(ep)
    book = catalog(task["intent"])
    binary = os.getenv("CU_TEST_CHROMIUM")

    class PauseAtDirectory(ExactPlanner):
        def navigate(self, view: View, memory: WorkerMemory) -> str:
            if view.title == DIRECTORY:
                raise Refused("Pause après mémorisation du poste")
            return book.action_title if view.title == HOME else DIRECTORY

    ledger.approve(ep, task["digest"])
    with pytest.raises(Refused, match="Pause"):
        execute(worker, ep, PauseAtDirectory(), PlaywrightDesk(origin, executable_path=binary))
    # Only the previously consulted source changes. The fixture version and cursor still match.
    observe = DirectoryDesk.observe

    def changed_source(desk: DirectoryDesk) -> Observation:
        seen = observe(desk)
        if seen.page == book.action_page:
            return replace(seen, fingerprint="0" * 64)
        return seen

    monkeypatch.setattr(DirectoryDesk, "observe", changed_source)
    ledger.approve(ep, task["digest"])
    with pytest.raises(Refused, match="fiche à l’origine du poste mémorisé"):
        execute(worker, ep, ExactPlanner(), PlaywrightDesk(origin, executable_path=binary))
    result = ledger.view(ep)
    assert result["phase"] == "review" and result["receipt"] is None
    events = [e["event"] for e in result["events"]]
    assert events.count("navigation_step") == 2
    assert "navigation_ready" not in events and "submit_dispatched" not in events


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


@pytest.mark.parametrize("outcome", ["desk_proof", "no_reply", "written_no_reply"])
def test_dispatch_audit_and_recovery_through_controller(tmp_path: Path, outcome: str) -> None:
    from contextlib import contextmanager

    from services.cu_sandbox.reference import Head

    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    worker = Ledger(ledger.path, clock)
    reference = SqliteReference(tmp_path / "cu.h4.sqlite")

    class Slow(SqliteReference):
        @contextmanager
        def pinned(self, key: str) -> Iterator[Head | None]:
            with super().pinned(key) as head:
                # The dispatch has already been journaled, with 1s left on this lease.
                clock.now += timedelta(seconds=2)
                yield head

    class Screen(Desk):
        def click(self, target: str) -> None:
            if target != "submit":
                return super().click(target)
            clock.now += timedelta(seconds=89)
            if outcome != "no_reply":
                super().click(target)
            raise TimeoutError("reply unavailable")

    desk = Ledger(
        ledger.path,
        clock,
        Slow(tmp_path / "cu.h4.sqlite") if outcome == "desk_proof" else reference,
    )
    screen = Screen(desk)
    with pytest.raises((Refused, TimeoutError)):
        execute(worker, ep, ExactPlanner(), screen)
    state = ledger.view(ep)
    events = [event["event"] for event in state["events"]]
    assert events.count("submit_dispatched") == 1
    assert worker.approved() == []
    assert state["phase"] == "review"
    if outcome == "desk_proof":
        assert state["receipt"] is None
        assert [r["status"] for r in state["attempts"]] == ["not_written"]
        dispatch = next(e["seq"] for e in state["events"] if e["event"] == "submit_dispatched")
        proof = next(e for e in state["events"] if e["event"] == "desk_confirmed_no_write")
        assert proof["detail"] == str(dispatch)
        assert state["can_approve"] and not state["can_resume_readback"]
        # A later dispatch has its own identity: A's proof cannot clear B's lost reply.
        ledger.approve(ep, seal)
        lease = worker.claim(ep)
        assert lease
        worker.submitting(ep, lease)
        worker.hold(ep, lease, "response lost", "before_submit")  # journal outranks stage label
        assert ledger.view(ep)["attempts"][-1]["status"] == "indeterminate"
        with pytest.raises(Refused, match="incertain"):
            ledger.approve(ep, seal)
    elif outcome == "no_reply":
        assert state["receipt"] is None and not state["can_approve"]
        assert state["attempts"][-1]["status"] == "indeterminate"
        with pytest.raises(Refused):
            worker.resume_readback(ep, seal)
        with pytest.raises(Refused, match="incertain"):
            ledger.approve(ep, seal)
    else:
        assert state["receipt"] is not None and not state["can_approve"]
        assert (
            state["can_resume_readback"] and state["attempts"][-1]["status"] == "unverified_write"
        )
        with pytest.raises(Refused):
            worker.resume_readback(ep, "a" * 64)
        assert worker.resume_readback(ep, seal)["phase"] == "readback_queued"
        assert worker.approve(ep, seal)["phase"] == "readback_queued"  # old client, no approval
        reread = Desk(desk)
        assert execute(worker, ep, WrongPlanner(), reread) and not reread.selected
        end = ledger.view(ep)
        assert end["receipt"] == state["receipt"] and end["phase"] == "verified"
        log = [e["event"] for e in end["events"]]
        assert all(
            log.count(name) == 1
            for name in (
                "human_approved",
                "readback_queued",
                "readback_requested",
                "submit_dispatched",
                "desk_registered",
                "independent_readback",
            )
        )


def test_v3_schema_quarantines_existing_heads_and_preserves_history(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from services.cu_sandbox import reference

    path = tmp_path / "old.sqlite"
    at = Clock().now
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(reference.SCHEMA.replace(", conflict INTEGER NOT NULL", ""))
        db.execute(
            "INSERT INTO scenario_reference_heads VALUES(?,?,?,?,?)",
            ("key", 8, at.isoformat(), "old", "A"),
        )
    create(path)
    create(path)  # repeated startup is harmless
    store = SqliteReference(path)
    head = store.head("key")
    assert head and head.revision == 8 and head.forecast_id == "A" and head.conflict
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        assert reference.advance(db, "key", at, "old", "retry") == 8
    assert store.head("key") == head
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        assert reference.advance(db, "key", at + timedelta(seconds=1), "fresh", "B") == 9
    current = store.head("key")
    assert current and current.forecast_id == "B" and not current.conflict


def test_reference_deduplicates_only_the_normalized_packet(tmp_path: Path) -> None:
    from services.cu_sandbox import reference

    store = create(tmp_path / "h4.sqlite")
    a = archive("cu-demo-r")
    a["reference_input_sha256"] = "e" * 64
    record(store, a)
    b = {**a, "input_sha256": "b" * 64, "forecast_id": "B"}
    record(store, b)
    assert a["reference_revision"] == b["reference_revision"] == 1
    changed = {**b, "reference_input_sha256": "c" * 64, "forecast_id": "C"}
    record(store, changed)
    head = reference.SqliteReference(store).head(str(a["reference_key"]))
    assert head and head.revision == 2 and head.conflict


def test_worker_asks_reference_before_first_click(tmp_path: Path) -> None:
    clock = Clock()
    ledger, store = desk_ledger(tmp_path / "cu.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    a = record(store, archive(f"cu-demo-{key}"))
    task = ledger.publish(key, a)
    ledger.approve("forecast-1", task["digest"])
    worker = Ledger(tmp_path / "cu.sqlite", clock)  # no H4 store: it cannot decide alone
    clock.now += timedelta(seconds=30)
    later = clock.now.isoformat()
    b = archive(f"cu-demo-{key}", "forecast-b")
    b.update(
        dict.fromkeys(("issued_at", "decision_at", "delivered_at", "knowledge_at"), later),
        observed_at=later,
        observations_available_at=later,
        graph_available_at=later,
    )
    assert record(store, b)["reference_revision"] == 2
    screen = Desk(ledger)
    with pytest.raises(Refused, match="plus récent"):
        execute(worker, "forecast-1", ExactPlanner(), screen)
    result = ledger.view("forecast-1")
    assert screen.selected == "" and result["receipt"] is None
    assert result["attempts"][-1]["status"] == "not_written"
    assert "submit_dispatched" not in [e["event"] for e in result["events"]]


def test_routes_are_opt_in_and_desk_requires_worker_lease(tmp_path: Path) -> None:
    clock = Clock()
    bodies: dict[str, dict[str, object]] = {}
    store = create(tmp_path / "api.h4.sqlite")
    app = FastAPI()
    register_computer_use_routes(
        app,
        clock,
        tmp_path / "api.sqlite",
        lambda forecast_id: bodies.get(forecast_id),
        SqliteReference(store),
    )
    client = TestClient(app)
    exercise = client.post("/hybrid/cu/exercises").json()
    assert exercise["model"] == "Qwen/Qwen3.5-27B"
    bodies["forecast-1"] = record(store, archive(exercise["site"]))
    operator = {"X-CU-Operator": exercise["operator_token"]}
    task = client.post(
        f"/hybrid/cu/exercises/{exercise['key']}/publish/forecast-1", headers=operator
    ).json()
    approved = client.post(
        "/hybrid/cu/tasks/forecast-1/approve", json={"digest": task["digest"]}, headers=operator
    )
    assert approved.status_code == 200 and approved.json()["phase"] == "approved"
    resume = "/hybrid/cu/tasks/forecast-1/resume-readback"
    body = {"digest": task["digest"]}
    assert client.post(resume, json=body).status_code == 403
    assert client.post(resume, json=body, headers=operator).status_code == 409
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


def test_pre_revision_shift_plan_evidence_replays_unchanged_and_never_writes(
    tmp_path: Path,
) -> None:
    from services.cu_sandbox import h4
    from services.cu_sandbox.decisions import digest

    site = "cu-demo-00000000-0000-0000-0000-000000000000"
    historical = archive(site)
    del historical["unit_ids"]  # the 142cae1 fixture shape
    # Digest computed by 142cae1 on the same archive: the historical format is kept.
    assert digest(h4.h4_comparison(historical, site)[0]) == (
        "0dd9f597fca6d42b61a0da723a73167f7f8841df62560c3f467b6b65e460c1e8"
    )
    clock = Clock()
    ledger, _ = desk_ledger(tmp_path / "old.sqlite", clock)
    key = uuid4()
    ledger.exercise(key)
    old = archive(f"cu-demo-{key}")
    task = ledger.publish(key, old)
    assert "reference" not in task["decision"]["source"]
    assert (
        ledger.replay_comparison("forecast-1", lambda _: old)["decision_sha256"]
        == (task["decision_sha256"])
    )
    assert not task["can_approve"]
    with pytest.raises(Refused, match="hors flux"):
        ledger.approve("forecast-1", task["digest"])


def test_reference_head_conflict_is_sticky_until_a_later_cutoff(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from services.cu_sandbox import reference

    path = create(tmp_path / "h4.sqlite")
    at = datetime(2026, 12, 1, 8, tzinfo=UTC)

    def advance(when: datetime, content: str) -> int | None:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return reference.advance(db, "k", when, content, content)

    store = SqliteReference(path)
    assert advance(at, "a") == 1 and not store.head("k").conflict  # type: ignore[union-attr]
    assert advance(at, "a") == 1  # identical resend
    assert advance(at, "b") == 2 and store.head("k").conflict  # type: ignore[union-attr]
    assert advance(at, "b") == 2 and advance(at, "a") == 3
    assert store.head("k").conflict  # type: ignore[union-attr]
    assert advance(at - timedelta(minutes=1), "old") is None
    assert advance(at + timedelta(minutes=1), "c") == 4
    assert not store.head("k").conflict  # type: ignore[union-attr]


def test_completed_desk_cannot_offer_a_second_submission(
    cleaning_workstation: tuple[Ledger, str],
) -> None:
    ledger, origin = cleaning_workstation
    episode = "forecast-1"
    ledger.approve(episode, ledger.view(episode)["digest"])
    token = ledger.claim(episode)
    assert token
    desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
    try:
        desk.open(episode, token)
        desk.snapshot()
        desk.click("priority-U1")
        assert desk.snapshot().selected == "priority-U1"
        desk.page.locator("[data-cu-status]").evaluate("el => el.textContent = el.dataset.after")
        with pytest.raises(RuntimeError, match="verrouillé"):
            desk.snapshot()
        assert ledger.view(episode)["receipt"] is None
    finally:
        desk.close()


def test_long_inference_keeps_exclusive_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.cu_sandbox import controller

    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    ledger.approve(ep, ledger.view(ep)["digest"])
    advanced, renewed = threading.Event(), threading.Event()
    original = ledger.renew

    def signal(episode: str, token: str, deadline: datetime) -> bool:
        ready = advanced.is_set()
        keep = original(episode, token, deadline)
        if ready and keep:
            renewed.set()
        return keep

    monkeypatch.setattr(controller, "RENEW_SECONDS", 0.01)
    monkeypatch.setattr(ledger, "renew", signal)

    class SlowPlanner(ExactPlanner):
        def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
            if expected != "submit":
                clock.now += timedelta(seconds=60)
                advanced.set()
                assert renewed.wait(3)
                clock.now += timedelta(seconds=40)
                assert Ledger(ledger.path, clock).claim(ep) is None
            return super().choose(snapshot, intent, expected)

    assert execute(ledger, ep, SlowPlanner(), Desk(ledger))
    assert ledger.view(ep)["phase"] == "verified"
    assert not any(t.name == "cu-lease" for t in threading.enumerate())


def test_renewal_capped_and_never_revives_old_lease(tmp_path: Path) -> None:
    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    token = ledger.claim(ep)
    assert token
    deadline = clock.now + timedelta(seconds=100)
    clock.now += timedelta(seconds=60)
    assert not ledger.renew(ep, token, deadline)
    clock.now = deadline - timedelta(seconds=1)
    assert ledger.view(ep)["phase"] == "running"
    clock.now = deadline
    later = deadline + timedelta(minutes=10)
    assert not ledger.renew(ep, token, later)
    ledger.approve(ep, seal)
    assert ledger.claim(ep)
    assert not ledger.renew(ep, token, later)


def test_busy_reference_requires_new_approval_after_proven_rollback(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    worker = Ledger(ledger.path, clock)
    path = tmp_path / "cu.h4.sqlite"
    desk = Ledger(ledger.path, clock, SqliteReference(path, timeout=0.01))
    with closing(sqlite3.connect(path)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(Refused, match="occupé"):
            execute(worker, ep, ExactPlanner(), Desk(desk))
    task = ledger.view(ep)
    assert task["phase"] == "review" and task["can_approve"]
    assert task["attempts"][-1]["status"] == "not_written"
    assert task["receipt"] is None and not task["can_close_uncertain"]
    assert worker.approved() == []
    with pytest.raises(Refused):
        ledger.close_uncertain(ep, seal)
    ledger.approve(ep, seal)
    assert execute(worker, ep, ExactPlanner(), Desk(desk))
    task = ledger.view(ep)
    assert task["phase"] == "verified"
    assert sum(e["event"] == "desk_registered" for e in task["events"]) == 1


def test_operator_closes_expired_uncertain_dispatch_without_retry(tmp_path: Path) -> None:
    clock = Clock()
    ledger, store = desk_ledger(tmp_path / "cu.sqlite", clock)
    key = uuid4()
    ledger.exercise(key, viewer="a" * 64, operator="b" * 64)
    ep = "forecast-1"
    ledger.publish(key, record(store, archive(f"cu-demo-{key}")))
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    token = ledger.claim(ep)
    assert token
    ledger.submitting(ep, token)
    app = FastAPI()
    register_computer_use_routes(app, clock, ledger.path, lambda _: None, ledger.reference)
    client = TestClient(app)
    url = f"/hybrid/cu/tasks/{ep}/close-uncertain"
    headers = {"X-CU-Operator": "b" * 64}
    body = {"digest": seal}
    assert client.post(url, json=body, headers=headers).status_code == 409
    clock.now += timedelta(seconds=91)
    assert ledger.view(ep)["can_close_uncertain"]
    assert client.post(url, json=body).status_code == 403
    assert client.post(url, json={"digest": "0" * 64}, headers=headers).status_code == 409
    for _ in range(2):
        task = client.post(url, json=body, headers=headers).json()
        assert task["phase"] == "closed_uncertain"
        assert not task["can_close_uncertain"] and not task["can_approve"]
        assert task["attempts"][-1]["status"] == "indeterminate"
        assert sum(e["event"] == "operator_closed_uncertain" for e in task["events"]) == 1
    assert ledger.claim(ep) is None
    with pytest.raises(Refused):
        ledger.approve(ep, seal)
    with pytest.raises(Refused):
        ledger.desk_write(ep, token, "U1")


def test_renewed_readback_keeps_original_receipt_and_approval(tmp_path: Path) -> None:
    ledger, clock, _ = prepared(tmp_path)
    ep = "forecast-1"
    seal = ledger.view(ep)["digest"]
    ledger.approve(ep, seal)
    first = ledger.claim(ep)
    assert first
    ledger.submitting(ep, first)
    receipt = ledger.desk_write(ep, first, "U1")
    ledger.hold(ep, first, "Interruption", "readback")
    with pytest.raises(Refused):
        ledger.close_uncertain(ep, seal)
    ledger.resume_readback(ep, seal)
    token = ledger.claim(ep)
    assert token
    clock.now += timedelta(seconds=60)
    assert ledger.renew(ep, token, clock.now + timedelta(minutes=5))
    clock.now += timedelta(seconds=40)
    assert ledger.view(ep)["phase"] == "reading"
    with pytest.raises(Refused):
        ledger.submitting(ep, token)
    seen = ledger.readback(ep, token)
    assert seen == receipt
    ledger.verify(ep, token, seen)
    task = ledger.view(ep)
    assert task["phase"] == "verified"
    events = [event["event"] for event in task["events"]]
    assert events.count("human_approved") == events.count("submit_dispatched") == 1
