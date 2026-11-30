"""Exercise the same sandbox routes, worker and persisted objects as the cockpit."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.computer_use_routes import register_computer_use_routes
from services.cu_sandbox import pressure
from services.cu_sandbox.controller import Decision, Snapshot, execute
from services.cu_sandbox.ledger import Ledger, Refused
from services.cu_sandbox.worker import PlaywrightDesk
from services.cu_sandbox.workflows import CASES


class FixturePlanner:
    """Deliberately deterministic, not a claim about Qwen's visual performance."""

    def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
        assert snapshot.synthetic_surface and snapshot.action == intent["action"]
        return Decision(expected, snapshot.sha256, 1.0)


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
        register_computer_use_routes(self.app, lambda: self.clock, path, self.archives.get)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.ledger = Ledger(path, lambda: self.clock)

    def stage(self, action: str) -> tuple[dict[str, str], dict[str, Any]]:
        ex = self.client.post("/hybrid/cu/exercises").json()
        archive = forecast_fixture(ex["site"], self.clock)
        self.archives[archive["forecast_id"]] = archive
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
        task = self.ledger.recommend(key, a)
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
        a = forecast_fixture(ex["site"], self.clock)
        self.archives[a["forecast_id"]] = a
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

    @unittest.skipUnless(os.getenv("HOSPITALOS_CU_BROWSER_TEST"), "requires Chromium")
    def test_real_browser_nine_operations_and_readback_only_retry(self) -> None:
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
            for action, case in CASES.items():
                with self.subTest(action=action):
                    ex, task = self.stage(action)
                    ep = task["episode"]
                    desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
                    execute(self.ledger, ep, FixturePlanner(), desk)
                    grant = {"X-CU-Viewer": ex["viewer_token"]}
                    url = f"/hybrid/cu/tasks/{ep}/replay"
                    feed = self.client.get(url, headers=grant).json()
                    self.assertEqual(feed["phase"], "verified")
                    steps = feed["steps"]
                    kinds = [s["kind"] for s in steps]
                    expected = ["start", "inspect", "click", "inspect", "click", "receipt"]
                    self.assertEqual(kinds, [*expected, "verified"])
                    clicks = [s for s in steps if s["kind"] == "click"]
                    self.assertEqual([s["target"] for s in clicks], [case.target, "submit"])
                    for step in clicks:
                        self.assertTrue(0 < step["px"] < 1 and 0 < step["py"] < 1)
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
            self.ledger.approve(ep, task["digest"])
            desk = PlaywrightDesk(origin, executable_path=os.getenv("CU_TEST_CHROMIUM"))
            execute(self.ledger, ep, FixturePlanner(), desk)
            grant = {"X-CU-Viewer": ex["viewer_token"]}
            feed = self.client.get(f"/hybrid/cu/tasks/{ep}/replay", headers=grant).json()
            kinds = [s["kind"] for s in feed["steps"]]
            self.assertEqual(kinds, ["start", "review", "resume", "receipt", "verified"])
        finally:
            server.should_exit = True
            worker.join(5)
            sock.close()
