from __future__ import annotations

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from scripts.latent_flow_benchmark import make_requests, meter
from scripts.latent_pilot_readiness import Capture, Shift, inspect, load_lines
from services.api.hybrid_app import create_app


def test_live_receipt_and_preservation_after_learning(tmp_path: Path) -> None:
    req = make_requests(181, 1, 87)[0]
    packet = req.model_dump(mode="json")
    at = req.origin.at
    clock = at
    db = tmp_path / "ledger.sqlite"
    with TestClient(create_app(clock=lambda: clock, latent_database=db)) as client:
        endpoint = "/hybrid/latent/scenarios"
        initial = client.post(endpoint, json=packet)
        assert initial.status_code == 200, initial.text
        original = initial.json()
        factual = {"origin": packet["origin"], "action": []}
        label_id = client.post("/hybrid/latent/forecast", json=factual).json()["forecast_id"]

        clock = at + timedelta(minutes=7)
        late = deepcopy(packet)
        late["origin"]["history"][-1]["available_at"] = clock.isoformat()
        response = client.post(endpoint, json=late, headers={"Idempotency-Key": "update-b"})
        assert response.status_code == 200, response.text
        updated = response.json()
        assert updated["observed_at"] == at.isoformat()
        assert updated["observations_available_at"] == clock.isoformat()
        assert updated["issued_at"] == clock.isoformat()
        assert updated["target_times"][-1] == (clock + timedelta(hours=4)).isoformat()
        assert updated["retrospective"][-1]["at"] == clock.isoformat()
        assert updated["forecast_id"] != original["forecast_id"]
        assert updated["graph_sha256"] == original["graph_sha256"]
        assert updated["heads_sha256"] == original["heads_sha256"]
        # A correction has its own issue. Reusing the old delivery key is a conflict.
        revision = deepcopy(late)
        uid = req.origin.wards[0].id
        revision["origin"]["history"][-1]["wards"][uid]["waiting"] += 8
        assert (
            client.post(
                endpoint, json=revision, headers={"Idempotency-Key": "update-b"}
            ).status_code
            == 409
        )
        other = client.post(endpoint, json=revision, headers={"Idempotency-Key": "update-c"}).json()
        assert (
            other["forecast_id"] != updated["forecast_id"]
            and other["observed_state"] != updated["observed_state"]
        )
        path, _ = meter(req, (), 17)
        y = [{w.id: line[i, :3].tolist() for i, w in enumerate(req.origin.wards)} for line in path]
        clock = at + timedelta(hours=4)
        learned = client.post(
            "/hybrid/latent/outcome",
            json={
                "forecast_id": label_id,
                "executed": factual,
                "trajectory": y,
                "available_at": clock.isoformat(),
            },
        )
        assert learned.status_code == 200 and learned.json()["model_version"] == 1
    with TestClient(create_app(clock=lambda: clock, latent_database=db)) as client:
        for saved in (original, updated, other):
            assert client.get(f"{endpoint}/{saved['forecast_id']}").json() == saved
        clock = at + timedelta(days=90)
        retry = client.post(endpoint, json=late, headers={"Idempotency-Key": "update-b"})
        assert retry.status_code == 200 and retry.json() == updated
        assert client.get(endpoint + "/missing").status_code == 404
        historical = client.post(endpoint + "/replay", json=packet)
        assert historical.status_code == 200
        archive = historical.json()
        assert archive["mode"] == "replay" and archive["model_version"] == 0
        assert (
            archive["issued_at"] == at.isoformat() and archive["recorded_at"] == clock.isoformat()
        )
        assert archive["plans"][0]["mean"] == original["plans"][0]["mean"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scenario_issues").fetchone()[0] == 4
        stored = conn.execute(
            "SELECT packet,effective_request,graph_sha,heads_sha FROM scenario_issues WHERE id=?",
            (updated["forecast_id"],),
        ).fetchone()
        assert json.loads(stored[0]) == late
        assert (
            json.loads(stored[1])["origin"]["at"].replace("Z", "+00:00") == updated["decision_at"]
        )
        for digest in stored[2:]:
            blob = conn.execute(
                "SELECT content FROM scenario_artifacts WHERE sha=?", (digest,)
            ).fetchone()[0]
            assert hashlib.sha256(blob).hexdigest() == digest


def test_readiness_clock_and_parallel_duplicates(tmp_path: Path) -> None:
    req = make_requests(181, 1, 87)[0]
    packet = req.model_dump(mode="json")
    at = req.origin.at
    endpoint = "/hybrid/latent/scenarios"
    answers = iter((at, at + timedelta(minutes=35)))
    with TestClient(
        create_app(clock=lambda: next(answers), latent_database=tmp_path / "slow")
    ) as client:
        r = client.post(endpoint, json=packet)
        assert r.status_code == 200, r.text
        result = r.json()
        assert (
            result["decision_at"] == at.isoformat()
            and result["issued_at"] == (at + timedelta(minutes=35)).isoformat()
        )
        selectable = [p for p in result["plans"] if p["available_to_recommend"]]
        assert selectable and all(m["start_min"] >= 35 for p in selectable for m in p["moves"])
        assert (
            result["selected_plan"]
            == min(selectable, key=lambda p: p["expected_wait_patient_minutes"])["id"]
        )
    with TestClient(create_app(clock=lambda: at, latent_database=tmp_path / "race")) as client:

        def send(_: int) -> dict[str, Any]:
            r = client.post(endpoint, json=packet, headers={"Idempotency-Key": "feed-revision-1"})
            assert r.status_code == 200, r.text
            payload = r.json()
            assert isinstance(payload, dict)
            return payload

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(send, range(2))
        assert left == right


def test_pilot_loan_keeps_its_appointment_and_expires_before_receipt(tmp_path: Path) -> None:
    base = (
        Path(__file__).resolve().parents[2] / "docs/decision_support/LATENT_PILOT_READINESS_EXAMPLE"
    )
    shifts = load_lines(base / "calendrier.jsonl", Shift)
    captures = load_lines(base / "captures.jsonl", Capture)
    _, requests = inspect(shifts, captures, [], "synthetic")
    (request,) = requests
    proposal = request.plans[0]
    assert proposal.reference_at == request.origin.at
    planned = request.origin.at + timedelta(minutes=proposal.moves[0].start_min)
    endpoint = "/hybrid/latent/scenarios"
    for stamp in (request.origin.at + timedelta(minutes=7), planned + timedelta(minutes=1)):
        ticks = iter((stamp, stamp + timedelta(seconds=2)))
        with TestClient(
            create_app(clock=ticks.__next__, latent_database=tmp_path / "site")
        ) as client:
            response = client.post(endpoint, json=request.model_dump(mode="json"))
            assert response.status_code == 200, response.text
            result = response.json()
            plans = {p["id"]: p for p in result["plans"]}
            if stamp < planned:
                loan = plans[proposal.id]
                assert loan["executable_at_issue"]
                assert loan["available_to_recommend"] == (not loan["requires_unit_review"])
                assert stamp + timedelta(minutes=loan["moves"][0]["start_min"]) == planned
            else:
                assert result["elapsed_candidate_ids"] == [proposal.id]
                assert set(plans) == {"no_op"}
            assert client.get(f"{endpoint}/{result['forecast_id']}").json() == result
