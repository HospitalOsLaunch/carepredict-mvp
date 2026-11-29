"""The opt-in HTTP boundary runs the native baselines and conditioned forecasts."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from fastapi.testclient import TestClient

from hospitalos.decision_support.snapshot import build_snapshot, load_profile
from hospitalos.operational.joint_history import workload_context
from services.api.hybrid_app import app, create_app

ORIGIN = datetime(2026, 3, 20, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)


def ward_observation(uid: str, kind: str, subject: str, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "obs_id": f"{uid}:{kind}:{subject}",
        "kind": kind,
        "subject": subject,
        "event_time": ORIGIN.isoformat(),
        "available_at": ORIGIN.isoformat(),
        "source": "test",
        "value": value,
    }


def request_body() -> dict[str, Any]:
    t = ORIGIN.isoformat()
    wards = []
    facts: list[dict[str, Any]] = []
    history = []
    for uid in ("A", "B"):
        observations = [ward_observation(uid, "bed", f"bed-{uid}", {"status": "clean"})]
        facts.extend(
            [
                {"kind": "unit", "id": uid, "staffed_beds": 1, "cleaning_teams": 1},
                {"kind": "bed", "id": f"bed-{uid}", "unit_id": uid, "state": "clean"},
            ]
        )
        for skill in ("IDE", "AS"):
            observations.append(
                ward_observation(
                    uid,
                    "roster_coverage",
                    skill,
                    {"skill": skill, "start": t, "end": (ORIGIN + HOUR).isoformat()},
                )
            )
        if uid == "A":
            observations.append(
                ward_observation(
                    uid,
                    "staff_shift",
                    "float",
                    {
                        "skill": "IDE",
                        "start": t,
                        "end": (ORIGIN + HOUR).isoformat(),
                        "status": "scheduled",
                    },
                )
            )
        wards.append({"hospital_id": "test", "unit_id": uid, "observations": observations})
        for day in (1, 2, 3):
            start = ORIGIN - timedelta(days=day)
            past = build_snapshot(
                [{**observations[0], "event_time": start, "available_at": start}],
                start,
                {**load_profile(), "unit_id": uid},
            )
            load_keys = {"IDE": workload_context(past, "IDE"), "AS": workload_context(past, "AS")}
            items = [
                ("workload", "IDE", 60 if uid == "B" else 0),
                ("workload", "AS", 0),
                ("arrivals", "all", day),
            ]
            if uid == "A":
                items.append(("reinforcement", "float", 1))
            for target, context, v in items:
                history.append(
                    {
                        "hospital_id": "test",
                        "unit_id": uid,
                        "sample_id": f"{uid}:{day}:{target}:{context}",
                        "target": target,
                        "start": start.isoformat(),
                        "end": (start + HOUR).isoformat(),
                        "available_at": (start + HOUR).isoformat(),
                        "context": load_keys[context] if target == "workload" else context,
                        "context_available_at": start.isoformat(),
                        "value": v,
                    }
                )
    return {
        "hybrid": {
            "hospital_id": "test",
            "at": t,
            "horizon_minutes": 60,
            "scenarios": 2,
            "expected_entities": [f"{f['kind']}:{f['id']}" for f in facts],
            "events": [
                {
                    "hospital_id": "test",
                    "event_id": f"{f['kind']}:{f['id']}",
                    "source": "test",
                    "event_time": t,
                    "available_at": t,
                    "fact": f,
                }
                for f in facts
            ],
        },
        "wards": wards,
        "history": history,
        "queries": [{"target": "arrivals", "unit_id": "B"}],
        "staffing": {
            "origin": {
                "as_of": t,
                "hours": 1,
                "units": [
                    {"unit_id": u, "reference_beds": 1, "minimum_staff": {"IDE": [0]}}
                    for u in ("A", "B")
                ],
                "mobiles": [
                    {
                        "resource_id": "float",
                        "home_unit": "A",
                        "skill": "IDE",
                        "eligible_units": ["A", "B"],
                        "start_hour": 0,
                        "end_hour": 1,
                    }
                ],
            },
            "plans": [
                {
                    "plan_id": "lend",
                    "moves": [
                        {
                            "resource_id": "float",
                            "from_unit": "A",
                            "to_unit": "B",
                            "start_hour": 0,
                            "end_hour": 1,
                        }
                    ],
                }
            ],
            "travel_hours": {"float": 0},
        },
    }


def _post(payload: dict[str, Any]) -> dict[str, Any]:
    with TestClient(app) as client:
        resp = client.post("/hybrid/dynamics/shadow", json=payload)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def test_native_routes_and_joint_history_consume_one_origin() -> None:
    payload = request_body()
    result = _post(payload)
    assert result["hybrid_no_op"]["action"]["kind"] == "no_op"
    assert all(w["metrics"] is not None for w in result["staffing_no_op"])
    assert result["forecasts"][0]["distribution"]["mean"] == 2
    network = result["network"]
    assert network["historical_blocks"] == 3 and network["assessment"]["selected_plan_id"] == "lend"
    plans = {p["plan_id"]: p for p in network["assessment"]["plans"]}
    assert plans["lend"]["expected_gain_minutes"] == 60
    later = {
        **payload["history"][0],
        "revision": 2,
        "value": 5000,
        "available_at": (ORIGIN + HOUR).isoformat(),
    }
    payload["history"].append(later)
    assert _post(payload) == result


def test_only_overlapping_history_can_rank_the_plans() -> None:
    payload = request_body()
    payload["history"] = [r for r in payload["history"] if r["sample_id"] != "B:3:workload:IDE"]
    result = _post(payload)
    assert result["network"]["assessment"] is None
    assert result["network"]["historical_blocks"] == 2
    assert result["forecasts"][0]["distribution"]["status"] == "ok"


def test_conflicting_or_malformed_native_feeds_get_422() -> None:
    with TestClient(app) as client:
        payload = request_body()
        payload["wards"][0]["observations"][0]["value"]["status"] = "occupied"
        assert client.post("/hybrid/dynamics/shadow", json=payload).status_code == 422
        payload = request_body()
        payload["wards"][0]["observations"].append(
            ward_observation("A", "admission_request", "missing", {})
        )
        assert client.post("/hybrid/dynamics/shadow", json=payload).status_code == 422
        payload = request_body()
        payload["wards"][0]["hospital_id"] = "other"
        assert client.post("/hybrid/dynamics/shadow", json=payload).status_code == 422


def test_cleaning_elapsed_uses_actual_start_with_completed_order_and_active_effect() -> None:
    payload = request_body()
    payload.pop("staffing")
    since = ORIGIN - timedelta(minutes=45)
    payload["hybrid"]["events"][1]["fact"]["state"] = "dirty"
    payload["wards"][0]["observations"][0]["value"] = {
        "status": "dirty",
        "cleaning_hours": {"support": [2], "weights": [1]},
    }
    row = {
        "hospital_id": "test",
        "commitment_id": "order",
        "effect_id": "ongoing",
        "version": 1,
        "source": "porter",
        "unit_id": "A",
        "resource_id": "bed-A",
        "kind": "cleaning",
        "status": "completed",
        "effect_state": "active",
        "requested_at": since.isoformat(),
        "started_at": since.isoformat(),
        "effective_from": since.isoformat(),
        "event_at": since.isoformat(),
        "available_at": since.isoformat(),
        "estimated_end": (ORIGIN + HOUR).isoformat(),
    }
    initial = payload["wards"][0]["observations"][0]
    initial["event_time"] = initial["available_at"] = (since - HOUR).isoformat()
    payload["commitments"] = [row, row]
    payload["queries"] = [{"target": "cleaning", "unit_id": "A", "effect_id": "ongoing"}]
    for day, minutes in enumerate((50, 60, 70), start=1):
        start = since - timedelta(days=day)
        end = start + timedelta(minutes=minutes)
        payload["history"].append(
            {
                "hospital_id": "test",
                "sample_id": f"job{day}",
                "target": "cleaning",
                "unit_id": "A",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "available_at": end.isoformat(),
            }
        )
    result = _post(payload)
    assert len(result["ledger"]["commitments"]) == 1
    assert result["forecasts"][0]["distribution"]["values"] == [5, 15, 25]
    assert result["hybrid_no_op"] is None
    assert "in_progress_cleaning_unrepresentable" in result["hybrid_reasons"]
    assert result["cleaning_bindings"][0]["source"] == "announced_eta"
    no_eta = {k: v for k, v in row.items() if k != "estimated_end"}
    learned = _post({**payload, "commitments": [no_eta]})
    assert learned["cleaning_bindings"][0]["source"] == "learned_residual"
    assert learned["cleaning_bindings"][0]["native_hours"] == {"support": [1], "weights": [1]}
    assert learned["staffing_no_op"][0]["metrics"] is not None
    later = {
        **row,
        "version": 2,
        "effect_state": "ended",
        "event_at": ORIGIN.isoformat(),
        "available_at": (ORIGIN + HOUR).isoformat(),
    }
    payload["commitments"].append(later)
    assert _post(payload) == result
    later["available_at"] = ORIGIN.isoformat()
    with TestClient(app) as client:
        assert client.post("/hybrid/dynamics/shadow", json=payload).status_code == 422


def add_native_fact(payload: dict[str, Any], fact: dict[str, Any]) -> None:
    key = f"{fact['kind']}:{fact['id']}"
    hybrid = payload["hybrid"]
    hybrid["expected_entities"].append(key)
    hybrid["events"].append({**hybrid["events"][0], "event_id": key, "fact": fact})


def test_native_transport_and_visible_revocation_must_agree() -> None:
    payload = request_body()
    payload.pop("staffing")
    at = ORIGIN.isoformat()
    payload["hybrid"]["events"][1]["fact"].update(state="occupied", occupant="patient")
    observations = payload["wards"][0]["observations"]
    observations[0]["value"]["status"] = "occupied"
    observations.append(
        ward_observation("A", "stay", "patient", {"present": True, "bed_id": "bed-A"})
    )
    add_native_fact(
        payload,
        {
            "kind": "patient",
            "id": "patient",
            "status": "admitted",
            "bed_id": "bed-A",
            "compatible_units": ["A"],
            "waiting_since": at,
        },
    )
    add_native_fact(
        payload,
        {
            "kind": "pool",
            "id": "porters",
            "resource": "transport",
            "unit_ids": ["A"],
            "available": 1,
        },
    )
    add_native_fact(
        payload,
        {
            "kind": "discharge",
            "id": "patient",
            "transport_required": True,
            "transport_pool_id": "porters",
            "transport_requested": True,
        },
    )
    row = {
        "hospital_id": "test",
        "commitment_id": "transfer",
        "effect_id": "booking",
        "version": 1,
        "source": "porter",
        "unit_id": "A",
        "resource_id": "porters",
        "subject_id": "patient",
        "kind": "transport",
        "status": "requested",
        "requested_at": at,
        "effective_from": at,
        "event_at": at,
        "available_at": at,
    }
    payload["commitments"] = [row]
    initial = _post(payload)
    assert len(initial["ledger"]["commitments"]) == 1
    assert "booked_transport_window_required" in initial["hybrid_reasons"]
    revoked = {
        **row,
        "version": 2,
        "status": "cancelled",
        "effect_state": "revoked",
        "available_at": (ORIGIN + HOUR).isoformat(),
    }
    payload["commitments"].append(revoked)
    assert _post(payload) == initial
    revoked["available_at"] = at
    with TestClient(app) as client:
        response = client.post("/hybrid/dynamics/shadow", json=payload)
    assert response.status_code == 422
    assert "Missing shared transport" in response.json()["detail"]


def test_native_bed_reservation_requires_an_effective_confirmation() -> None:
    payload = request_body()
    payload.pop("staffing")
    at = ORIGIN.isoformat()
    payload["hybrid"]["events"][1]["fact"]["reserved_for"] = "patient"
    add_native_fact(
        payload,
        {
            "kind": "patient",
            "id": "patient",
            "status": "waiting",
            "compatible_units": ["A"],
            "waiting_since": at,
        },
    )
    payload["wards"][0]["observations"].append(
        ward_observation(
            "A",
            "admission_request",
            "patient",
            {
                "expected_arrival": at,
                "arrival_delay": {"support": [0], "weights": [1]},
                "care": [],
                "admission_task_minutes": 0,
            },
        )
    )
    row = {
        "hospital_id": "test",
        "commitment_id": "request",
        "effect_id": "assignment",
        "version": 1,
        "source": "bedboard",
        "unit_id": "A",
        "resource_id": "bed-A",
        "subject_id": "patient",
        "kind": "bed_reservation",
        "status": "requested",
        "requested_at": at,
        "effective_from": at,
        "event_at": at,
        "available_at": at,
    }
    payload["commitments"] = [row]
    with TestClient(app) as client:
        response = client.post("/hybrid/dynamics/shadow", json=payload)
    assert response.status_code == 422
    assert "Missing shared reservation" in response.json()["detail"]
    payload["commitments"].append({**row, "version": 2, "status": "confirmed", "confirmed": 1})
    updated = _post(payload)
    assert updated["ledger"]["commitments"][0]["confirmed"] == 1
    assert "bed_reservation_unrepresentable" in updated["staffing_no_op"][0]["reasons"]
    payload["placement"] = {
        "source": "ward",
        "available_at": at,
        "wards": [
            {"unit_id": "A", "delay_minutes": {"support": [0], "weights": [1]}, "parallel_slots": 1}
        ],
    }
    updated = _post(payload)
    assert not updated["staffing_no_op"][0]["reasons"]
    assert updated["staffing_no_op"][0]["placement"][0]["admission_cdf"] == [1.0]
    payload["staffing"] = request_body()["staffing"]
    historical = _post(payload)["network"]
    assert historical["assessment"] is None
    assert "placement_requires_h24_plus_background" in historical["reasons"]
    # The previously issued reservation may already be moving, with unknown residual time.
    for revision in payload["commitments"]:
        revision["effective_from"] = revision["requested_at"] = (ORIGIN - HOUR).isoformat()
    stale = _post(payload)
    assert "bed_reservation_unrepresentable" in stale["staffing_no_op"][0]["reasons"]


def test_an_hourly_arrival_with_unknown_presence_cannot_initialize_the_queue() -> None:
    payload = request_body()
    payload.pop("staffing")
    admission = ward_observation(
        "A",
        "admission_request",
        "future",
        {
            "expected_arrival": ORIGIN.isoformat(),
            "arrival_delay": {"support": [0, 1], "weights": [1, 1]},
            "care": [],
            "admission_task_minutes": 0,
        },
    )
    payload["wards"][0]["observations"].append(admission)
    with TestClient(app) as client:
        response = client.post("/hybrid/dynamics/shadow", json=payload)
    assert response.status_code == 422
    assert "current queue" in response.json()["detail"]


def test_known_future_ward_admission_is_retained_or_reported_by_each_engine() -> None:
    payload = request_body()
    payload.pop("staffing")
    payload["hybrid"]["horizon_minutes"] = 120
    for ward in payload["wards"]:
        for row in ward["observations"]:
            if row["kind"] == "roster_coverage":
                row["value"]["end"] = (ORIGIN + 2 * HOUR).isoformat()
    payload["wards"][0]["observations"].append(
        ward_observation(
            "A",
            "admission_request",
            "future",
            {
                "expected_arrival": (ORIGIN + HOUR).isoformat(),
                "arrival_delay": {"support": [0], "weights": [1]},
                "care": [],
                "admission_task_minutes": 0,
            },
        )
    )
    result = _post(payload)
    assert result["hybrid_no_op"] is None
    assert result["hybrid_reasons"] == ["future_ward_admission_requires_shared_identity:future"]
    assert result["staffing_no_op"][0]["metrics"]["admissions_by_end"] == 1
    payload["wards"][0]["observations"][-1]["value"]["expected_arrival"] = (
        ORIGIN + 2 * HOUR
    ).isoformat()
    assert _post(payload)["hybrid_no_op"] is not None
    payload["wards"][0]["observations"][-1]["value"]["expected_arrival"] = (
        ORIGIN + HOUR / 2
    ).isoformat()
    with TestClient(app) as client:
        response = client.post("/hybrid/dynamics/shadow", json=payload)
    assert response.status_code == 422
    assert "Subhour arrival" in response.json()["detail"]


def test_silent_feed_can_ingest_without_browser_and_repair_bad_delivery(tmp_path: Path) -> None:
    from hospitalos.operational.observation_journal import ObservationJournal
    from services.api.observation_feed import ObservationFeed

    journal = ObservationJournal(tmp_path / "first.sqlite")
    at = ORIGIN + HOUR
    feed = ObservationFeed(tmp_path / "feed", journal)
    raw = json.dumps(request_body()).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = feed.root / "origins" / (digest + ".json")
    path.write_bytes(b"partial")
    feed.scan(lambda: at)
    assert (feed.status_dir / "origins" / path.with_suffix(".mismatch").name).exists()
    path.write_bytes(raw)
    feed.scan(lambda: at)
    episodes = journal.list_episodes(at)
    assert len(episodes) == 1 and episodes[0].mode == "retrospective"
    eid = episodes[0].episode_id
    marker = feed.status_dir / "origins" / path.name
    assert json.loads(marker.read_bytes()) == {"status": "recorded", "episode_id": eid}
    marker.unlink()  # Interrupted between SQLite commit and file acknowledgment.
    feed.scan(lambda: at)
    assert journal.list_episodes(at) == episodes
    with TestClient(create_app(observation_journal=journal, clock=lambda: at)) as client:
        public = client.get("/hybrid/dynamics/monitor").json()
        assert len(public) == 1 and public[0]["episode_id"] == eid
        assert "selected_plan_id" not in public[0]
        assert client.get("/hybrid/dynamics/monitor/" + eid).status_code == 200
    journal.close()
    fresh = ObservationJournal(tmp_path / "replacement.sqlite")
    try:
        rebuilt = ObservationFeed(feed.root, fresh)
        assert rebuilt.status_dir != feed.status_dir
        rebuilt.scan(lambda: at)
        assert fresh.list_episodes(at)[0].episode_id == eid
    finally:
        fresh.close()


def test_origin_and_later_measurement_arrive_without_clicks(tmp_path: Path) -> None:
    from hospitalos.operational.observation_journal import ObservationJournal
    from services.api.observation_feed import ObservationFeed

    journal = ObservationJournal(tmp_path / "observed.sqlite")
    feed = ObservationFeed(tmp_path / "arrivals", journal)
    time = [ORIGIN]

    def clock() -> datetime:
        return time[0]

    def publish(lane: str, body: dict[str, Any]) -> Path:
        raw = json.dumps(body).encode()
        dest = feed.root / lane / (hashlib.sha256(raw).hexdigest() + ".json")
        dest.write_bytes(raw)
        return dest

    try:
        payload = request_body()
        publish("origins", payload)
        # Lifespan starts collection even when the GUI never sends a request.
        with TestClient(
            create_app(observation_journal=journal, observation_inbox=feed.root, clock=clock)
        ) as client:
            deadline = monotonic() + 5
            while not (episodes := journal.list_episodes(clock())):
                assert monotonic() < deadline
                sleep(0.02)
            eid = episodes[0].episode_id
            q = journal.view(eid, clock()).episode.forecasts[0]
            report = {
                "kind": "event",
                "source": "ward_log",
                "query_id": q.query_id,
                "sample": {
                    "hospital_id": "test",
                    "unit_id": "B",
                    "target": "arrivals",
                    "sample_id": "count-B",
                    "start": ORIGIN.isoformat(),
                    "end": (ORIGIN + HOUR).isoformat(),
                    "available_at": (ORIGIN + HOUR).isoformat(),
                    "value": 4,
                },
            }
            path = publish("receipts", {"episode_id": eid, "receipt": report})
            feed.scan(clock)
            assert not (feed.status_dir / "receipts" / path.name).exists()
            time[0] += HOUR
            feed.scan(clock)
            result = client.get("/hybrid/dynamics/monitor/" + eid).json()
            row = next(r for r in result if r["target"] == "arrivals")
            assert row["absolute_error"] == 2 and row["query_id"] == q.query_id
            assert row["window_start"] == ORIGIN.isoformat().replace("+00:00", "Z")
            assert journal.list_episodes(clock())[0].receipt_count == 1
            resp = client.post("/hybrid/dynamics/shadow", json=payload)
            assert resp.headers["X-HospitalOS-Observation-Id"] == eid
            assert len(journal.list_episodes(clock())) == 1
    finally:
        journal.close()
