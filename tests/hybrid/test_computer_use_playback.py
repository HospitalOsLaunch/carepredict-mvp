"""Exercise the same sandbox routes, worker and persisted objects as the cockpit."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from services.api.computer_use_routes import register_computer_use_routes
from services.cu_research.planner import View
from services.cu_sandbox import pressure
from services.cu_sandbox.controller import Decision, Qwen27B, Snapshot, WorkerMemory, execute
from services.cu_sandbox.decisions import digest
from services.cu_sandbox.ledger import Ledger, Refused
from services.cu_sandbox.reference import Head, SqliteReference, create, record
from services.cu_sandbox.worker import PlaywrightDesk
from services.cu_sandbox.workflows import CASES


def fixture_choice(context: dict[str, Any]) -> str:
    """Stateless model double. Only the supplied memory resolves the directory."""
    if context["mode"] == "write":
        return str(context["expected"])
    links = context["links"]
    if "Annuaire des postes" in links:
        return "Annuaire des postes"
    if context["title"] == "Annuaire des postes":
        return str(context["system"]) if context["system"] in links else ""
    candidates = [label for label in links if label in context["goal"]]
    return str(candidates[0]) if len(candidates) == 1 else ""


def forecast_fixture(site: str, now: datetime) -> dict[str, Any]:
    t = now.isoformat()
    return {
        "forecast_id": f"f-{site}",
        "hospital_id": site,
        "mode": "live",
        "knowledge_at": t,
        "observed_at": t,
        "observations_available_at": t,
        "graph_available_at": t,
        "decision_at": t,
        "issued_at": t,
        "delivered_at": t,
        "horizon_hours": 4,
        "step_minutes": 30,
        "bundle_id": "bundle",
        "input_sha256": "a" * 64,
        "flow_readout": "legacy_work_only",
        "unit_ids": ["U0", "U1"],
        "target_times": [(now + timedelta(minutes=30 * i)).isoformat() for i in range(1, 9)],
        "risk_resources": ["waiting", "beds", "nursing_backlog"],
        "limits": [[2, 12, 70], [3, 10, 75]],
        "targets": ["waiting", "occupied", "nursing_backlog_minutes", "arrivals"],
        "plans": [
            {
                "id": "no_op",
                "executable_at_issue": True,
                "risks": [[[0.1, 0.1, 0.1], [0.85, 0.75, 0.9]] for _ in range(8)],
                "mean": [[[0, 3, 4, 0], [4, 11, 80, 2]] for _ in range(8)],
            }
        ],
    }


class PlaybackTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.clock = datetime(2026, 12, 1, 8, tzinfo=UTC)
        path = Path(temp.name) / "synthetic.sqlite"
        self.app = FastAPI()
        self.archives: dict[str, dict[str, Any]] = {}
        self.path = path
        self.h4_path = create(Path(temp.name) / "h4.sqlite")
        self.h4 = SqliteReference(self.h4_path)
        register_computer_use_routes(self.app, lambda: self.clock, path, self.archives.get, self.h4)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.ledger = Ledger(path, lambda: self.clock, self.h4)

    def emit(self, bulletin: dict[str, Any], units: list[str] | None = None) -> dict[str, Any]:
        """Archive a bulletin in the live H4 store; the cockpit is not involved."""
        if units:
            bulletin["unit_ids"] = units
        self.archives[bulletin["forecast_id"]] = record(self.h4_path, bulletin)
        return bulletin

    def stage(self, action: str) -> tuple[dict[str, str], dict[str, Any]]:
        ex = self.client.post("/hybrid/cu/exercises").json()
        archive = self.emit(forecast_fixture(ex["site"], self.clock))
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        url = f"{prefix}/forecasts/{archive['forecast_id']}/recommend"
        headers = {"X-CU-Operator": ex["operator_token"]}
        _, fields = pressure.RULES[action]
        facts: dict[str, Any] = dict.fromkeys(fields, True)
        facts.update(ide_u0=3, ide_u1=2)
        body = {"effective_at": self.clock.isoformat(), "facts": facts}
        self.assertEqual(self.client.post(prefix + "/context", json=body).status_code, 403)
        self.assertEqual(
            self.client.post(prefix + "/context", json=body, headers=headers).status_code, 200
        )
        self.assertEqual(self.client.post(url).status_code, 403)
        spectator = {"X-CU-Operator": ex["viewer_token"]}
        self.assertEqual(self.client.post(url, headers=spectator).status_code, 403)
        task = self.client.post(url, headers=headers).json()
        self.assertEqual(task["intent"]["action"], action)
        self.assertEqual(
            self.client.get(
                f"/hybrid/cu/tasks/{task['episode']}/comparison-check",
                headers={"X-CU-Viewer": ex["viewer_token"]},
            ).json(),
            {"decision_sha256": task["decision_sha256"], "mode": "h4_multidomain_recomputed"},
        )
        self.assertEqual(self.client.post(url, headers=headers).json()["digest"], task["digest"])
        approve = f"/hybrid/cu/tasks/{task['episode']}/approve"
        body = {"digest": task["digest"]}
        self.assertEqual(self.client.post(approve, json=body).status_code, 403)
        self.assertEqual(self.client.post(approve, json=body, headers=spectator).status_code, 403)
        approved = self.client.post(approve, headers=headers, json=body)
        self.assertEqual(approved.json()["phase"], "approved")
        for secret in (ex["viewer_token"], ex["operator_token"]):
            self.assertNotIn(secret, json.dumps(task))
        return ex, task

    def test_scopes_and_state_changes(self) -> None:
        for action, case in CASES.items():
            with self.subTest(action=action):
                ex, task = self.stage(action)
                ep = task["episode"]
                grant = {"X-CU-Viewer": ex["viewer_token"]}
                url = f"/hybrid/cu/tasks/{ep}/replay"
                for bad in (ex["key"], ex["operator_token"], "", "f" * 64):
                    inaccessible = self.client.get(url, headers={"X-CU-Viewer": bad})
                    self.assertEqual(inaccessible.status_code, 404)
                self.assertEqual(self.client.get(url, headers=grant).json()["steps"], [])
                self.assertEqual(self.client.post(url, headers=grant).status_code, 405)
                token = self.ledger.claim(ep)
                assert token
                with self.assertRaises(Refused):
                    self.ledger.apply(ep, ex["viewer_token"], case.target)
                with self.assertRaises(Refused):
                    self.ledger.apply(ep, token, "priority-U0")
                receipt = self.ledger.apply(ep, token, case.target)
                self.assertEqual(self.ledger.apply(ep, token, case.target), receipt)
                self.assertEqual(self.ledger.readback(ep, token), receipt)
                self.ledger.verify(ep, token, receipt)
                with self.ledger.reader() as db:
                    row = db.execute(
                        "SELECT payload FROM cu_objects WHERE episode=?", (ep,)
                    ).fetchone()
                    self.assertEqual(json.loads(row[0]), case.after)
                feed = self.client.get(url, headers=grant)
                self.assertIn("no-store", feed.headers["cache-control"])
                self.assertEqual(feed.json()["phase"], "verified")
                self.assertNotIn("click", [s["kind"] for s in feed.json()["steps"]])
                self.assertEqual(self.ledger.view(ep)["phase"], "verified")
                self.assertEqual(self.ledger.view(ep)["attempts"][-1]["status"], "verified")
                self.assertEqual(self.ledger.view(ep)["effect_on_pressure"], "not_measured")

    def test_h4_gate_ranking_abstention_and_future_information(self) -> None:
        site = "cu-demo-ranking"
        a = forecast_fixture(site, self.clock)

        def compare(**facts: Any) -> dict[str, Any]:
            t = self.clock.isoformat()
            return pressure.compare(
                a,
                site,
                "point",
                self.clock,
                {
                    "effective_at": t,
                    "recorded_at": t,
                    "state": pressure.freeze(pressure.Facts.model_validate(facts)),
                },
            )

        self.assertIsNone(compare()["selected"])
        self.assertIsNone(compare(discharge_authorized=True, departure_to_record=True)["selected"])
        facts = {"ide_u0": 3, "ide_u1": 2, "relief_authorized": True, "roster_authorized": True}
        self.assertEqual(compare(**facts)["selected"], "change_roster_assignment")
        # A donor unit also forecast under pressure must not be stripped of staff.
        a["plans"][0]["risks"][4][0][2] = 0.75
        self.assertEqual(compare(**facts)["selected"], "publish_relief_mission")
        self.assertEqual(
            compare(
                room_released=True,
                cleaning_order_validated=True,
                arrival_witnessed=True,
                arrival_to_record=True,
            )["selected"],
            "register_confirmed_arrival",
        )
        # Administrative alternatives for the same risk have no supported benefit ordering.
        self.assertIsNone(
            compare(
                room_released=True,
                cleaning_order_validated=True,
                orientation_validated=True,
                destination_confirmed=True,
            )["selected"]
        )
        with self.assertRaises(ValueError):
            compare(winner="publish_relief_mission")
        for step in a["plans"][0]["risks"]:
            step[1] = [0.1, 0.1, 0.1]
        self.assertIsNone(compare(**facts)["selected"])
        a["plans"][0]["risks"][3][1][0] = float("nan")
        with self.assertRaises(ValueError):
            compare(**facts)
        a = forecast_fixture(site, self.clock)
        a["graph_available_at"] = (self.clock + timedelta(seconds=1)).isoformat()
        with self.assertRaises(ValueError):
            compare(**facts)
        a = forecast_fixture(site, self.clock)
        a["flow_readout"] = "action_state"
        with self.assertRaises(ValueError):
            compare(**facts)

    def test_corrected_handover_blocks_write_but_original_evidence_replays(self) -> None:
        ex, task = self.stage("reserve_bed_for_transfer")
        ep = task["episode"]
        token = self.ledger.claim(ep)
        assert token
        self.ledger.submitting(ep, token)
        self.clock += timedelta(seconds=1)
        headers = {"X-CU-Operator": ex["operator_token"]}
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        corrected = {"effective_at": ex["anchor"], "facts": {"bed_free_compatible": False}}
        self.assertEqual(
            self.client.post(prefix + "/context", json=corrected, headers=headers).status_code, 200
        )
        with self.assertRaisesRegex(Refused, "modifié"):
            self.ledger.apply(ep, token, CASES["reserve_bed_for_transfer"].target)
        grant = {"X-CU-Viewer": ex["viewer_token"]}
        check = self.client.get(f"/hybrid/cu/tasks/{ep}/comparison-check", headers=grant)
        self.assertEqual(check.json()["decision_sha256"], task["decision_sha256"])
        archive = self.archives[task["intent"]["forecast_id"]]
        archive["plans"][0]["risks"][0][1][0] = 0.99
        self.assertEqual(
            self.client.get(f"/hybrid/cu/tasks/{ep}/comparison-check", headers=grant).status_code,
            409,
        )
        refused = self.ledger.view(ep)
        self.assertEqual(refused["phase"], "rejected")
        self.assertIsNone(refused["receipt"])
        self.assertEqual(refused["attempts"][-1]["status"], "rejected")
        dispatch = next(e["seq"] for e in refused["events"] if e["event"] == "submit_dispatched")
        proofs = [e["detail"] for e in refused["events"] if e["event"] == "desk_confirmed_no_write"]
        self.assertEqual(proofs, [str(dispatch)])
        self.assertFalse(refused["can_approve"])
        replay = self.client.get(
            f"/hybrid/cu/tasks/{ep}/replay", headers={"X-CU-Viewer": ex["viewer_token"]}
        ).json()
        self.assertEqual((replay["phase"], replay["steps"][-1]["kind"]), ("rejected", "rejected"))

    def test_receipt_time_does_not_refresh_physical_census(self) -> None:
        site = "cu-demo-test"
        a = forecast_fixture(site, self.clock)
        a["observed_at"] = (self.clock - timedelta(minutes=30)).isoformat()
        with self.assertRaises(ValueError):
            pressure.forecast(a, site, self.clock)

    def test_multi_action_deadline_is_physical_and_replay_stays_stable(self) -> None:
        from uuid import UUID

        ex = self.client.post("/hybrid/cu/exercises").json()
        key = UUID(ex["key"])
        self.ledger.observe_context(
            key, self.clock, pressure.Facts(arrival_witnessed=True, arrival_to_record=True)
        )
        a = forecast_fixture(ex["site"], self.clock)
        a["observed_at"] = (self.clock - timedelta(minutes=29)).isoformat()
        task = self.ledger.recommend(key, self.emit(a))
        deadline = self.clock + timedelta(minutes=1)
        self.assertEqual(task["intent"]["write_before"], deadline.isoformat())
        self.ledger.approve(task["episode"], task["digest"])
        self.clock = deadline
        self.assertIsNone(self.ledger.claim(task["episode"]))
        self.assertIsNone(self.ledger.view(task["episode"])["receipt"])
        self.assertEqual(
            self.ledger.replay_comparison(task["episode"], lambda _: a)["decision_sha256"],
            task["decision_sha256"],
        )

    def test_expired_after_dispatch_without_receipt_is_not_replayed(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        lease = self.ledger.claim(ep)
        assert lease
        self.ledger.submitting(ep, lease)
        self.clock += timedelta(seconds=91)
        self.assertNotIn(ep, self.ledger.approved())
        result = self.ledger.view(ep)
        self.assertEqual(result["attempts"][-1]["status"], "indeterminate")
        self.assertFalse(result["can_approve"])

    def test_expired_queue_item_does_not_block_next_and_late_facts_cannot_authorize(self) -> None:
        _, old = self.stage("publish_relief_mission")
        self.clock += timedelta(minutes=30)
        self.assertIsNone(self.ledger.claim(old["episode"]))
        self.assertEqual(self.ledger.view(old["episode"])["attempts"][-1]["status"], "not_written")
        _, fresh = self.stage("publish_relief_mission")
        self.assertIsNotNone(self.ledger.claim(fresh["episode"]))
        ex = self.client.post("/hybrid/cu/exercises").json()
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        a = self.emit(forecast_fixture(ex["site"], self.clock))
        headers = {"X-CU-Operator": ex["operator_token"]}
        self.clock += timedelta(seconds=1)
        self.client.post(
            prefix + "/context",
            json={
                "effective_at": ex["anchor"],
                "facts": {"arrival_witnessed": True, "arrival_to_record": True},
            },
            headers=headers,
        ).raise_for_status()
        self.assertEqual(
            self.client.post(
                f"{prefix}/forecasts/{a['forecast_id']}/recommend", headers=headers
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(f"{prefix}/forecasts/absent/recommend", headers=headers).status_code,
            404,
        )

    def bulletin_b(self, a: dict[str, Any], at: datetime, *, calm: bool = False) -> dict[str, Any]:
        """A later bulletin as the live engine issues it: every clock moves together."""
        b = forecast_fixture(a["hospital_id"], at)
        b["forecast_id"] = f"{a['forecast_id']}-{at:%H%M%S}"
        if calm:
            for step in b["plans"][0]["risks"]:
                step[1] = [0.1, 0.1, 0.1]
        return b

    def assert_a_untouched(self, ep: str, task: dict[str, Any], reason: str) -> None:
        after = self.ledger.view(ep)
        self.assertIsNone(after["receipt"])
        self.assertFalse(after["can_approve"])
        self.assertNotIn("desk_registered", [e["event"] for e in after["events"]])
        self.assertIn(reason, after["reason"] or after["attempts"][-1]["detail"])
        self.assertEqual(after["decision_sha256"], task["decision_sha256"])
        self.assertEqual(
            self.ledger.replay_comparison(ep, self.archives.get)["decision_sha256"],
            task["decision_sha256"],
        )
        with self.assertRaises(Refused):
            self.ledger.approve(ep, task["digest"])

    def test_live_h4_published_without_cockpit_blocks_leased_write(self) -> None:
        """A under pressure; B, still under pressure, reaches only the H4 store."""
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        a = self.archives[task["intent"]["forecast_id"]]
        worker = Ledger(self.path, lambda: self.clock)  # the claim queue has no H4 store
        lease = worker.claim(ep)
        assert lease
        self.clock += timedelta(seconds=60)  # same handover and desk; lease still valid
        self.assertEqual(self.emit(self.bulletin_b(a, self.clock))["reference_revision"], 2)
        check = self.client.get(f"/hybrid/cu/desk/{ep}/reference", headers={"X-CU-Lease": lease})
        self.assertEqual(check.status_code, 409)
        target = CASES["open_surge_reception"].target
        reply = self.client.post(
            f"/hybrid/cu/desk/{ep}/apply", json={"target": target}, headers={"X-CU-Lease": lease}
        )
        self.assertEqual(reply.status_code, 409)
        self.assertEqual(self.ledger.view(ep)["attempts"][-1]["status"], "rejected")
        self.assert_a_untouched(ep, task, "plus récent")

    def test_h4_published_during_the_write_is_ordered_after_it(self) -> None:
        """The desk reads A's revision, B is published, the desk finishes writing A."""
        _, task = self.stage("open_surge_reception")
        ep, target = task["episode"], CASES["open_surge_reception"].target
        a = self.archives[task["intent"]["forecast_id"]]
        lease = self.ledger.claim(ep)
        assert lease
        read, finish = threading.Event(), threading.Event()
        store, path, clock = self.h4, self.path, lambda: self.clock
        seen: dict[str, Any] = {}

        class Paused:
            def head(self, key: str) -> Head | None:
                return store.head(key)

            @contextmanager
            def pinned(self, key: str) -> Iterator[Head | None]:
                with store.pinned(key) as head:
                    read.set()  # A's revision is read; its order is not committed yet
                    finish.wait(5)
                    yield head
                    # Deterministic: the H4 lock may only be released once A is committed.
                    seen["receipt_at_unlock"] = Ledger(path, clock).view(ep)["receipt"]

        desk = Ledger(self.path, lambda: self.clock, Paused())

        def write_a() -> None:
            try:
                seen["receipt"] = desk.apply(ep, lease, target)
            except Exception as exc:  # reported through the assertion below
                seen["error"] = exc

        def publish_b() -> None:
            b = self.emit(self.bulletin_b(a, self.clock + timedelta(seconds=30)))
            seen["revision"] = b["reference_revision"]
            seen["receipt_when_b_landed"] = Ledger(self.path, lambda: self.clock).view(ep)[
                "receipt"
            ]

        writer = threading.Thread(target=write_a)
        writer.start()
        self.assertTrue(read.wait(5))
        publisher = threading.Thread(target=publish_b)
        publisher.start()
        publisher.join(0.5)
        self.assertTrue(publisher.is_alive(), "B must wait for A's commit")
        finish.set()
        writer.join(5)
        publisher.join(5)
        self.assertNotIn("error", seen)
        self.assertIsNotNone(seen["receipt"])
        self.assertEqual(seen["receipt_at_unlock"], seen["receipt"])
        self.assertEqual(seen["revision"], 2)
        self.assertEqual(seen["receipt_when_b_landed"], seen["receipt"])
        # A is written before B: its receipt stays verifiable, never written twice.
        self.ledger.hold(ep, lease, "TimeoutError", "readback")
        self.ledger.approve(ep, task["digest"])
        retry = self.ledger.claim(ep)
        assert retry
        self.assertEqual(self.ledger.apply(ep, retry, target), seen["receipt"])
        self.ledger.verify(ep, retry, seen["receipt"])
        final = self.ledger.view(ep)
        self.assertEqual([e["event"] for e in final["events"]].count("desk_registered"), 1)
        self.assertEqual(final["attempts"][-1]["status"], "verified")

    def test_ledger_without_h4_store_never_writes_a_first_h4_order(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep, target = task["episode"], CASES["open_surge_reception"].target
        worker = Ledger(self.path, lambda: self.clock)
        lease = worker.claim(ep)
        assert lease
        with self.assertRaisesRegex(Refused, "première écriture"):
            worker.apply(ep, lease, target)
        with self.assertRaises(Refused):
            worker.reference_check(ep, lease)
        self.assertIsNone(self.ledger.view(ep)["receipt"])

    def test_live_h4_without_pressure_dequeues_approved_order(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        self.clock += timedelta(seconds=60)
        a = self.archives[task["intent"]["forecast_id"]]
        self.emit(self.bulletin_b(a, self.clock, calm=True))
        self.assertIsNone(self.ledger.claim(ep))
        self.assert_a_untouched(ep, task, "plus récent")

    def test_contradictory_live_h4_at_same_instant_needs_review(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        a = self.archives[task["intent"]["forecast_id"]]
        rival = self.bulletin_b(a, self.clock, calm=True)  # same instant, different content
        self.assertEqual(self.emit(rival)["reference_revision"], 2)
        self.assertIsNone(self.ledger.claim(ep))
        self.assert_a_untouched(ep, task, "contradictoires")

    def test_duplicate_older_replay_h8_or_other_units_leave_order_writable(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        a = self.archives[task["intent"]["forecast_id"]]
        resent = json.loads(json.dumps(a))
        later = (self.clock + timedelta(seconds=20)).isoformat()
        resent.update(forecast_id="f-resent", issued_at=later, delivered_at=later)
        self.assertEqual(self.emit(resent)["reference_revision"], 1)
        older = self.bulletin_b(a, self.clock - timedelta(minutes=2))
        self.assertIsNone(self.emit(older)["reference_revision"])
        self.clock += timedelta(seconds=60)
        replayed = self.bulletin_b(a, self.clock, calm=True)
        replayed["mode"] = "replay"
        self.assertIsNone(self.emit(replayed)["reference_key"])
        h8 = self.bulletin_b(a, self.clock, calm=True)
        h8["horizon_hours"] = 8
        other_units = self.bulletin_b(a, self.clock + timedelta(seconds=1), calm=True)
        for bulletin, units in ((h8, None), (other_units, ["U2"])):
            published = self.emit(bulletin, units)
            self.assertNotEqual(published["reference_key"], a["reference_key"])
            self.assertEqual(published["reference_revision"], 1)
        lease = self.ledger.claim(ep)
        assert lease
        receipt = self.ledger.apply(ep, lease, CASES["open_surge_reception"].target)
        self.assertEqual(receipt["digest"], task["digest"])

    def slow_store(self, wait: timedelta) -> Any:
        """The H4 lock is granted only after `wait`, as if a publication held it."""
        store, test = self.h4, self

        class Slow:
            def head(self, key: str) -> Head | None:
                return store.head(key)

            @contextmanager
            def pinned(self, key: str) -> Iterator[Head | None]:
                with store.pinned(key) as head:
                    test.clock += wait
                    yield head

        return Slow()

    def test_lease_expiring_while_waiting_for_h4_lock_writes_nothing(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        lease = self.ledger.claim(ep)
        assert lease
        desk = Ledger(self.path, lambda: self.clock, self.slow_store(timedelta(seconds=91)))
        with self.assertRaisesRegex(Refused, "Bail expiré pendant"):
            desk.apply(ep, lease, CASES["open_surge_reception"].target)
        self.assertNotIn(ep, self.ledger.approved())  # the sweep records the lost lease
        after = self.ledger.view(ep)
        self.assertIsNone(after["receipt"])
        self.assertNotIn("desk_registered", [e["event"] for e in after["events"]])
        self.assertEqual(after["attempts"][-1]["status"], "not_written")

    def test_write_window_closing_while_waiting_for_h4_lock_writes_nothing(self) -> None:
        from uuid import UUID

        ex = self.client.post("/hybrid/cu/exercises").json()
        key = UUID(ex["key"])
        self.ledger.observe_context(
            key, self.clock, pressure.Facts(arrival_witnessed=True, arrival_to_record=True)
        )
        a = forecast_fixture(ex["site"], self.clock)
        a["observed_at"] = (self.clock - timedelta(minutes=29)).isoformat()
        task = self.ledger.recommend(key, self.emit(a))
        self.assertEqual(
            task["intent"]["write_before"], (self.clock + timedelta(minutes=1)).isoformat()
        )
        self.ledger.approve(task["episode"], task["digest"])
        lease = self.ledger.claim(task["episode"])
        assert lease
        desk = Ledger(self.path, lambda: self.clock, self.slow_store(timedelta(seconds=61)))
        with self.assertRaisesRegex(Refused, "Créneau expiré pendant"):
            desk.apply(task["episode"], lease, CASES[task["intent"]["action"]].target)
        self.assertIsNone(self.ledger.view(task["episode"])["receipt"])

    def test_same_instant_conflict_blocks_both_bulletins_and_their_resends(self) -> None:
        """A says calm, B says tension, both before any proposal: neither may authorise."""
        ex = self.client.post("/hybrid/cu/exercises").json()
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        headers = {"X-CU-Operator": ex["operator_token"]}
        _, fields = pressure.RULES["open_surge_reception"]
        facts: dict[str, Any] = dict.fromkeys(fields, True)
        facts.update(ide_u0=3, ide_u1=2)
        self.client.post(
            prefix + "/context",
            json={"effective_at": self.clock.isoformat(), "facts": facts},
            headers=headers,
        ).raise_for_status()
        calm = forecast_fixture(ex["site"], self.clock)
        calm["forecast_id"] = "f-calm"
        for step in calm["plans"][0]["risks"]:
            step[1] = [0.1, 0.1, 0.1]
        self.assertEqual(self.emit(calm)["reference_revision"], 1)
        tension = self.emit(forecast_fixture(ex["site"], self.clock))
        self.assertEqual(tension["reference_revision"], 2)
        task = self.client.post(
            f"{prefix}/forecasts/{tension['forecast_id']}/recommend", headers=headers
        ).json()
        self.assertEqual(task["intent"]["action"], "open_surge_reception")
        self.assertFalse(task["can_approve"])
        self.assertIn("contradictoires", task["reason"])
        approve = f"/hybrid/cu/tasks/{task['episode']}/approve"
        body = {"digest": task["digest"]}
        self.assertEqual(self.client.post(approve, json=body, headers=headers).status_code, 409)
        resent = json.loads(json.dumps(tension))
        later = (self.clock + timedelta(seconds=5)).isoformat()
        resent.update(forecast_id="f-tension-again", issued_at=later, delivered_at=later)
        self.assertEqual(self.emit(resent)["reference_revision"], 2)
        calm_again = json.loads(json.dumps(calm))
        calm_again.update(forecast_id="f-calm-again", issued_at=later, delivered_at=later)
        self.assertEqual(self.emit(calm_again)["reference_revision"], 3)
        self.assertEqual(self.client.post(approve, json=body, headers=headers).status_code, 409)
        self.assertEqual(self.ledger.view(task["episode"])["phase"], "proposed")

    def test_rebuilt_h4_store_reusing_the_revision_number_does_not_authorise_a(self) -> None:
        _, task = self.stage("open_surge_reception")
        ep = task["episode"]
        a = self.archives[task["intent"]["forecast_id"]]
        self.h4_path.unlink()
        create(self.h4_path)
        b = self.emit(self.bulletin_b(a, self.clock + timedelta(seconds=1), calm=True))
        self.assertEqual((b["reference_key"], b["reference_revision"]), (a["reference_key"], 1))
        lease = self.ledger.claim(ep)
        self.assertIsNone(lease)
        self.assert_a_untouched(ep, task, "autre bulletin")

    def test_ledger_without_h4_store_cannot_approve(self) -> None:
        from uuid import UUID

        ex = self.client.post("/hybrid/cu/exercises").json()
        key = UUID(ex["key"])
        self.ledger.observe_context(
            key, self.clock, pressure.Facts(arrival_witnessed=True, arrival_to_record=True)
        )
        task = self.ledger.recommend(key, self.emit(forecast_fixture(ex["site"], self.clock)))
        self.assertTrue(task["can_approve"])
        worker = Ledger(self.path, lambda: self.clock)
        self.assertFalse(worker.view(task["episode"])["can_approve"])
        with self.assertRaisesRegex(Refused, "ni approbation"):
            worker.approve(task["episode"], task["digest"])
        self.assertEqual(self.ledger.view(task["episode"])["phase"], "proposed")

    def test_pre_revision_evidence_replays_unchanged_and_never_writes(self) -> None:
        from uuid import UUID

        site = "cu-demo-00000000-0000-0000-0000-000000000000"
        # Digest computed by 142cae1 on the same archive: the historical format is kept.
        self.assertEqual(
            digest(pressure.forecast(forecast_fixture(site, self.clock), site, self.clock)),
            "5d2e8c8716c579dc63d504c8e2ae8b8890537f2303d83d72789286675bcf1cd6",
        )
        ex = self.client.post("/hybrid/cu/exercises").json()
        key = UUID(ex["key"])
        self.ledger.observe_context(
            key, self.clock, pressure.Facts(arrival_witnessed=True, arrival_to_record=True)
        )
        old = forecast_fixture(ex["site"], self.clock)  # no reference fields: pre-revision
        self.archives[old["forecast_id"]] = old
        task = self.ledger.recommend(key, old)
        self.assertNotIn("reference", task["decision"]["forecast"])
        self.assertEqual(
            self.ledger.replay_comparison(task["episode"], self.archives.get)["decision_sha256"],
            task["decision_sha256"],
        )
        self.assertFalse(task["can_approve"])
        with self.assertRaisesRegex(Refused, "hors flux"):
            self.ledger.approve(task["episode"], task["digest"])

    def test_unmeasured_effect_after_unverified_write_is_not_reported_as_success(self) -> None:
        _, task = self.stage("register_confirmed_departure")
        ep = task["episode"]
        token = self.ledger.claim(ep)
        assert token
        receipt = self.ledger.apply(ep, token, CASES["register_confirmed_departure"].target)
        self.ledger.hold(ep, token, "TimeoutError", "readback")
        held = self.ledger.view(ep)
        self.assertEqual(held["phase"], "review")
        self.assertEqual(held["attempts"][-1]["status"], "unverified_write")
        self.ledger.approve(ep, task["digest"])
        retried = self.ledger.claim(ep)
        assert retried
        self.ledger.verify(ep, retried, receipt)
        final = self.ledger.view(ep)
        self.assertEqual([x["status"] for x in final["attempts"]], ["unverified_write", "verified"])
        self.assertEqual(final["effect_on_pressure"], "not_measured")

    def test_stale_source_and_mismatched_readback_fail_closed(self) -> None:
        for action, case in CASES.items():
            with self.subTest(action=action):
                _, task = self.stage(action)
                ep = task["episode"]
                token = self.ledger.claim(ep)
                assert token
                with self.ledger.tx() as db:
                    db.execute("UPDATE cu_objects SET payload='{}' WHERE episode=?", (ep,))
                with self.assertRaisesRegex(Refused, "périmé"):
                    self.ledger.apply(ep, token, case.target)
                self.assertIsNone(self.ledger.view(ep)["receipt"])
                with self.assertRaises(Refused):
                    self.ledger.approve(ep, task["digest"])
                # A rejected order is terminal. A separate exercise tests corrupted post-state.
                _, task = self.stage(action)
                ep = task["episode"]
                token = self.ledger.claim(ep)
                assert token
                receipt = self.ledger.apply(ep, token, case.target)
                with self.ledger.tx() as db:
                    db.execute("UPDATE cu_objects SET payload='{}' WHERE episode=?", (ep,))
                with self.assertRaises(Refused):
                    self.ledger.readback(ep, token)
                with self.assertRaises(Refused):
                    self.ledger.verify(ep, token, receipt)

    def test_frame_is_episode_scoped_expires_and_prunes(self) -> None:
        import base64

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
            "/x8AAusB9Wl6zOgAAAAASUVORK5CYII="
        )
        ex, task = self.stage("publish_relief_mission")
        other, task2 = self.stage("change_roster_assignment")
        ep = task["episode"]
        token = self.ledger.claim(ep)
        assert token
        seq = self.ledger.record_step(ep, token, "inspect", png=png)
        url = f"/hybrid/cu/tasks/{ep}/replay/frames/{seq}"
        grant = {"X-CU-Viewer": ex["viewer_token"]}
        other_grant = {"X-CU-Viewer": other["viewer_token"]}
        self.assertEqual(self.client.get(url, headers=grant).content, png)
        self.assertEqual(self.client.get(url, headers=other_grant).status_code, 404)
        cross = self.client.get(url.replace(ep, task2["episode"]), headers=other_grant)
        self.assertEqual(cross.status_code, 404)
        self.clock += timedelta(minutes=2)
        feed = self.client.get(f"/hybrid/cu/tasks/{ep}/replay?after={seq}", headers=grant).json()
        self.assertEqual((feed["phase"], feed["steps"]), ("lease_expired", []))
        self.clock += timedelta(days=7)
        self.assertEqual(self.client.get(url, headers=grant).status_code, 404)
        self.ledger.exercise(uuid4())
        with self.ledger.reader() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cu_steps").fetchone()[0], 0)

    def test_expired_worker_needs_operator_and_only_reads_existing_order(self) -> None:
        _, task = self.stage("publish_relief_mission")
        ep = task["episode"]
        token = self.ledger.claim(ep)
        assert token
        receipt = self.ledger.apply(ep, token, CASES["publish_relief_mission"].target)
        self.clock += timedelta(hours=2)
        self.assertEqual(self.ledger.view(ep)["phase"], "review")
        with self.assertRaises(Refused):
            self.ledger.verify(ep, token, receipt)
        self.ledger.approve(ep, task["digest"])
        replacement = self.ledger.claim(ep)
        assert replacement
        self.assertEqual(self.ledger.readback(ep, replacement), receipt)
        self.ledger.verify(ep, replacement, receipt)
        events = [r["event"] for r in self.ledger.view(ep)["events"]]
        self.assertEqual(events.count("desk_registered"), 1)
        self.assertIn("readback_requested", events)

    @contextmanager
    def serve(self) -> Iterator[tuple[str, list[dict[str, Any]]]]:
        prompts: list[dict[str, Any]] = []

        @self.app.post("/v1/chat/completions")
        def completions(body: dict[str, Any]) -> dict[str, Any]:
            content = body["messages"][0]["content"]
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
            context = json.loads(content[0]["text"].splitlines()[-1])
            prompts.append(context)
            decision = {
                "target": fixture_choice(context),
                "screen_sha256": context["screen_sha256"],
                "confidence": 0.95,
            }
            return {"choices": [{"message": {"content": json.dumps(decision)}}]}

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", access_log=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        try:
            for _ in range(500):
                if server.started:
                    break
                time.sleep(0.01)
            self.assertTrue(server.started)
            yield origin, prompts
        finally:
            server.should_exit = True
            worker.join(5)
            sock.close()

    @unittest.skipUnless(os.getenv("HOSPITALOS_CU_BROWSER_TEST"), "requires Chromium")
    def test_real_browser_nine_operations_and_readback_only_retry(self) -> None:
        with self.serve() as (origin, prompts):
            planner = Qwen27B(origin, "local-fixture")
            for action, case in CASES.items():
                with self.subTest(action=action):
                    prompts.clear()
                    ex, task = self.stage(action)
                    ep = task["episode"]
                    desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
                    execute(self.ledger, ep, planner, desk)
                    grant = {"X-CU-Viewer": ex["viewer_token"]}
                    url = f"/hybrid/cu/tasks/{ep}/replay"
                    feed = self.client.get(url, headers=grant).json()
                    self.assertEqual(feed["phase"], "verified")
                    steps = feed["steps"]
                    kinds = [s["kind"] for s in steps]
                    expected = [
                        "start",
                        *(["navigate"] * 4),
                        "inspect",
                        "click",
                        "inspect",
                        "click",
                        "receipt",
                    ]
                    self.assertEqual(kinds, [*expected, "verified"])
                    self.assertEqual([p["mode"] for p in prompts], ["navigate"] * 3 + ["write"] * 2)
                    self.assertEqual(len({p["goal"] for p in prompts}), 1)
                    self.assertIn(case.title, prompts[0]["goal"])
                    self.assertIn(case.choice, prompts[0]["goal"])
                    self.assertIsNone(prompts[0]["system"])
                    self.assertEqual([p["system"] for p in prompts[2:]], [case.system] * 3)
                    self.assertNotIn("Poste responsable :", prompts[2]["text"])
                    self.assertEqual(fixture_choice(dict(prompts[2], system=None, history=[])), "")
                    self.assertTrue(all("expected" not in p for p in prompts[:3]))
                    self.assertEqual(prompts[4]["history"][:-1], prompts[3]["history"])
                    self.assertIn(case.choice, prompts[4]["history"][-1])
                    navigation = [s for s in steps if s["kind"] == "navigate"]
                    self.assertEqual(len({s["frame"] for s in navigation}), 4)
                    self.assertTrue(all(s["target"] is None for s in navigation))
                    clicks = [s for s in steps if s["kind"] == "click"]
                    self.assertEqual([s["target"] for s in clicks], [case.target, "submit"])
                    for step in clicks:
                        self.assertTrue(0 < step["px"] < 1 and 0 < step["py"] < 1)
                    for step in [*navigation, *clicks]:
                        image = self.client.get(f"{url}/frames/{step['frame']}", headers=grant)
                        self.assertEqual(image.headers["content-type"], "image/png")
                        self.assertGreater(len(image.content), 1024)
                    self.assertEqual(steps[-1]["frame"], steps[-2]["frame"])
            ex, task = self.stage("publish_relief_mission")
            ep = task["episode"]
            token = self.ledger.claim(ep)
            assert token
            self.ledger.apply(ep, token, CASES["publish_relief_mission"].target)
            self.ledger.hold(ep, token, "interruption")
            resume = self.client.post(
                f"/hybrid/cu/tasks/{ep}/resume-readback",
                headers={"X-CU-Operator": ex["operator_token"]},
                json={"digest": task["digest"]},
            )
            self.assertEqual(resume.status_code, 200, resume.text)
            self.assertEqual(resume.json()["phase"], "readback_queued")
            desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
            prompts.clear()
            execute(self.ledger, ep, planner, desk)
            self.assertEqual(prompts, [])
            grant = {"X-CU-Viewer": ex["viewer_token"]}
            feed = self.client.get(f"/hybrid/cu/tasks/{ep}/replay", headers=grant).json()
            kinds = [s["kind"] for s in feed["steps"]]
            self.assertEqual(kinds, ["start", "review", "resume", "receipt", "verified"])
            self.assertEqual(
                [e["event"] for e in self.ledger.view(ep)["events"]].count("human_approved"), 1
            )

            # B reaches the engine store but never the cockpit or the worker queue.
            # The real preflight must get a 409 before Playwright sends even the first click.
            _, stale = self.stage("open_surge_reception")
            stale_ep = stale["episode"]
            archive = self.archives[stale["intent"]["forecast_id"]]
            self.clock += timedelta(seconds=30)
            self.emit(self.bulletin_b(archive, self.clock))
            clicks_sent: list[str] = []

            class CountingDesk(PlaywrightDesk):
                def click(self, target: str) -> None:
                    clicks_sent.append(target)
                    super().click(target)

            desk = CountingDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
            queue = Ledger(self.path, lambda: self.clock)  # real worker: no local reference
            with self.assertRaises(HTTPError) as refused:
                execute(queue, stale_ep, planner, desk)
            self.assertEqual(refused.exception.code, 409)
            self.assertEqual(clicks_sent, [])
            result = self.ledger.view(stale_ep)
            self.assertIsNone(result["receipt"])
            self.assertEqual(result["attempts"][-1]["status"], "not_written")
            self.assertNotIn("submit_dispatched", [event["event"] for event in result["events"]])
            self.assertEqual(prompts, [])

    @unittest.skipUnless(os.getenv("HOSPITALOS_CU_BROWSER_TEST"), "requires Chromium")
    def test_new_h4_after_selection_blocks_the_confirmation_click(self) -> None:
        action = "reserve_bed_for_transfer"
        ex, task = self.stage(action)
        ep = task["episode"]
        archive = self.archives[task["intent"]["forecast_id"]]
        with self.serve() as (origin, prompts):
            planner = Qwen27B(origin, "local-fixture")
            decide = planner.choose

            def supersede(snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
                decision = decide(snapshot, intent, expected)
                if expected == "submit":
                    self.clock += timedelta(seconds=30)
                    self.emit(self.bulletin_b(archive, self.clock))
                return decision

            desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
            queue = Ledger(self.path, lambda: self.clock)
            with (
                patch.object(planner, "choose", side_effect=supersede),
                patch.object(desk, "click", wraps=desk.click) as click,
                self.assertRaises(HTTPError) as refused,
            ):
                execute(queue, ep, planner, desk)
            self.assertEqual(refused.exception.code, 409)
            click.assert_called_once_with(CASES[action].target)
            self.assertEqual(prompts[-1]["expected"], "submit")
            state = self.ledger.view(ep)
            events = [event["event"] for event in state["events"]]
            self.assertIn("navigation_selected", events)
            self.assertNotIn("submit_dispatched", events)
            self.assertNotIn("desk_registered", events)
            self.assertIsNone(state["receipt"])
            self.assertEqual(state["attempts"][-1]["status"], "not_written")
            feed = self.client.get(
                f"/hybrid/cu/tasks/{ep}/replay", headers={"X-CU-Viewer": ex["viewer_token"]}
            ).json()
            clicks = [step["target"] for step in feed["steps"] if step["kind"] == "click"]
            self.assertEqual(clicks, [CASES[action].target])

    @unittest.skipUnless(os.getenv("HOSPITALOS_CU_BROWSER_TEST"), "requires Chromium")
    def test_worker_cli_resumes_directory_then_only_rereads_a_registered_order(self) -> None:
        # The first process uses an earlier clock so its abandoned lease has expired when
        # the actual CLI starts. The H4 bulletin remains valid for the approved operation.
        self.clock = datetime.now(UTC) - timedelta(minutes=3)
        sends: list[str] = []
        interrupt_readback = True

        @self.app.middleware("http")
        async def observe_desk(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            path = request.url.path
            if request.method == "POST" and path.endswith("/apply"):
                sends.append(path)
            response = await call_next(request)
            if interrupt_readback and sends and path.endswith("/receipt"):
                return JSONResponse({"unverified": True})
            return response

        with self.serve() as (origin, prompts):
            action = "send_orientation_request"
            ex, task = self.stage(action)
            ep = task["episode"]
            planner = Qwen27B(origin, "local-fixture")
            navigate = planner.navigate

            def interrupt(view: View, memory: WorkerMemory) -> str:
                if len(prompts) == 2:
                    raise KeyboardInterrupt
                return navigate(view, memory)

            queue = Ledger(self.path, lambda: self.clock)
            desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
            with (
                patch.object(planner, "navigate", side_effect=interrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                execute(queue, ep, planner, desk)
            interrupted = self.ledger.view(ep)
            events = [e["event"] for e in interrupted["events"]]
            self.assertEqual(events.count("navigation_step"), 2)
            self.assertNotIn("navigation_ready", events)
            self.assertNotIn("submit_dispatched", events)
            self.assertEqual(sends, [])
            self.assertIsNone(interrupted["receipt"])

            self.clock = datetime.now(UTC)
            self.assertEqual(self.ledger.approved(), [])
            self.assertEqual(self.ledger.view(ep)["phase"], "review")
            operator = {"X-CU-Operator": ex["operator_token"]}
            digest_body = {"digest": task["digest"]}
            url = f"/hybrid/cu/tasks/{ep}"
            approved = self.client.post(url + "/approve", headers=operator, json=digest_body)
            self.assertEqual(approved.status_code, 200, approved.text)
            env = {
                **os.environ,
                "HOSPITALOS_CU_DB": str(self.path),
                "HOSPITALOS_CU_BASE_URL": origin,
                "QWEN_BASE_URL": origin,
                "QWEN_API_KEY": "local-fixture",
            }
            if binary := os.getenv("CU_TEST_CHROMIUM"):
                env["HOSPITALOS_CU_CHROMIUM"] = binary
            cmd = [sys.executable, "-m", "services.cu_sandbox.worker", "--once"]
            subprocess.run(cmd, env=env, check=True, timeout=90)

            held = self.ledger.view(ep)
            self.assertEqual(held["phase"], "review")
            self.assertIsNotNone(held["receipt"])
            self.assertEqual(held["attempts"][-1]["status"], "unverified_write")
            self.assertEqual([p["mode"] for p in prompts], ["navigate"] * 3 + ["write"] * 2)
            directory = prompts[2]
            self.assertEqual(directory["goal"], prompts[0]["goal"])
            self.assertEqual(directory["system"], CASES[action].system)
            self.assertNotIn("Poste responsable :", directory["text"])
            self.assertEqual(fixture_choice(dict(directory, system=None, history=[])), "")
            self.assertEqual(len(directory["history"]), 2)

            interrupt_readback = False
            resume = self.client.post(url + "/resume-readback", headers=operator, json=digest_body)
            self.assertEqual(resume.status_code, 200, resume.text)
            # Receipt recovery remains available even when the model service is deconfigured.
            del env["QWEN_BASE_URL"], env["QWEN_API_KEY"]
            subprocess.run(cmd, env=env, check=True, timeout=90)
            final = self.ledger.view(ep)
            self.assertEqual(final["phase"], "verified")
            self.assertEqual(final["receipt"], held["receipt"])
            self.assertEqual(sends, [f"/hybrid/cu/desk/{ep}/apply"])
            self.assertEqual(len(prompts), 5)
            events = [e["event"] for e in final["events"]]
            self.assertEqual(events.count("human_approved"), 2)
            self.assertEqual(events.count("navigation_step"), 3)
            for name in (
                "navigation_resumed",
                "navigation_ready",
                "navigation_selected",
                "submit_dispatched",
                "desk_registered",
                "readback_requested",
                "independent_readback",
            ):
                self.assertEqual(events.count(name), 1, name)
