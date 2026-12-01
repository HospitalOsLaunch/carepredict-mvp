"""Use the actual H4 engine + immutable archive, never a templated forecast response."""

import json
import os
from datetime import datetime
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def test_actual_h4_archive_to_approved_admin_record_and_readback(tmp_path: Path) -> None:
    if find_spec("hospitalos") is None:
        if os.environ.get("HOSPITALOS_REQUIRE_H4_INTEGRATION"):
            pytest.fail("The real hospitalos engine is required.")
        pytest.skip("Only desk sources installed in this checkout.")
    from services.cu_sandbox.ledger import Ledger

    packet = json.loads(
        (Path(__file__).resolve().parents[2] / "web/src/fixtures/shift-plan-demo.json").read_text()
    )["packet"]
    at = datetime.fromisoformat(packet["origin"]["at"])
    db = tmp_path / "desk"
    build = import_module("services.api.hybrid_app").create_app
    app = build(clock=lambda: at, latent_database=tmp_path / "world", computer_use_database=db)
    with TestClient(app) as client:
        ex = client.post("/hybrid/cu/exercises").json()
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        operator = {"X-CU-Operator": ex["operator_token"]}
        client.post(
            prefix + "/context",
            json={
                "effective_at": ex["anchor"],
                "facts": {"arrival_witnessed": True, "arrival_to_record": True},
            },
            headers=operator,
        ).raise_for_status()
        packet["origin"]["hospital_id"] = ex["site"]
        packet.update(shift_plan=None, flow_readout=None, generate_plans=False, plans=[])
        # Deliberately stressed synthetic census, not performance or calibration evidence.
        packet["origin"]["history"][-1]["wards"]["U1"]["waiting"] = 30
        packet["thresholds"]["U1"]["queue_patients"] = 1
        f = client.post(
            "/hybrid/latent/scenarios", json=packet, headers={"Idempotency-Key": ex["key"]}
        )
        assert f.status_code == 200, f.text
        archive = f.json()
        proposal = client.post(
            f"{prefix}/forecasts/{archive['forecast_id']}/recommend", headers=operator
        )
        assert proposal.status_code == 200, proposal.text
        task = proposal.json()
        assert (
            task["phase"] == "proposed" and task["intent"]["action"] == "register_confirmed_arrival"
        )
        i = archive["unit_ids"].index("U1")
        r = archive["risk_resources"].index("waiting")
        ref = next(arm for arm in archive["plans"] if arm["id"] == "no_op")
        assert task["decision"]["forecast"]["peaks"]["waiting"]["p"] == max(
            step[i][r] for step in ref["risks"]
        )
        ep = task["episode"]
        client.post(
            f"/hybrid/cu/tasks/{ep}/approve", headers=operator, json={"digest": task["digest"]}
        ).raise_for_status()
        ledger = Ledger(db, lambda: at)
        token = ledger.claim(ep)
        assert token
        lease = {"X-CU-Lease": token}
        receipt = client.post(
            f"/hybrid/cu/desk/{ep}/apply", headers=lease, json={"target": "arrival-A12"}
        ).json()
        read = client.get(f"/hybrid/cu/desk/{ep}/receipt", headers=lease).json()
        assert read == receipt and read["forecast_id"] == archive["forecast_id"]
        ledger.verify(ep, token, read)
        assert ledger.view(ep)["attempts"][-1]["status"] == "verified"
        assert (
            client.get(
                f"/hybrid/cu/tasks/{ep}/comparison-check",
                headers={"X-CU-Viewer": ex["viewer_token"]},
            ).json()["decision_sha256"]
            == task["decision_sha256"]
        )


def test_newer_live_h4_from_the_engine_blocks_the_leased_write(tmp_path: Path) -> None:
    """B goes through the real live H4 route only; the cockpit never sees it."""
    if find_spec("hospitalos") is None:
        if os.environ.get("HOSPITALOS_REQUIRE_H4_INTEGRATION"):
            pytest.fail("The real hospitalos engine is required.")
        pytest.skip("Only desk sources installed in this checkout.")
    from datetime import timedelta

    from services.cu_sandbox.ledger import Ledger

    packet = json.loads(
        (Path(__file__).resolve().parents[2] / "web/src/fixtures/shift-plan-demo.json").read_text()
    )["packet"]
    now = [datetime.fromisoformat(packet["origin"]["at"])]
    db = tmp_path / "desk"
    build = import_module("services.api.hybrid_app").create_app
    app = build(clock=lambda: now[0], latent_database=tmp_path / "world", computer_use_database=db)
    with TestClient(app) as client:
        ex = client.post("/hybrid/cu/exercises").json()
        prefix = f"/hybrid/cu/exercises/{ex['key']}"
        operator = {"X-CU-Operator": ex["operator_token"]}
        client.post(
            prefix + "/context",
            json={
                "effective_at": ex["anchor"],
                "facts": {"arrival_witnessed": True, "arrival_to_record": True},
            },
            headers=operator,
        ).raise_for_status()
        packet["origin"]["hospital_id"] = ex["site"]
        packet.update(shift_plan=None, flow_readout=None, generate_plans=False, plans=[])
        packet["origin"]["history"][-1]["wards"]["U1"]["waiting"] = 30
        packet["thresholds"]["U1"]["queue_patients"] = 1
        a = client.post("/hybrid/latent/scenarios", json=packet, headers={"Idempotency-Key": "a"})
        assert a.status_code == 200, a.text
        a = a.json()
        assert a["mode"] == "live" and a["reference_revision"] == 1
        task = client.post(f"{prefix}/forecasts/{a['forecast_id']}/recommend", headers=operator)
        assert task.status_code == 200, task.text
        task = task.json()
        ep = task["episode"]
        client.post(
            f"/hybrid/cu/tasks/{ep}/approve", headers=operator, json={"digest": task["digest"]}
        ).raise_for_status()
        token = Ledger(db, lambda: now[0]).claim(ep)  # the worker queue has no H4 store
        assert token
        lease = {"X-CU-Lease": token}
        assert client.get(f"/hybrid/cu/desk/{ep}/reference", headers=lease).status_code == 200

        now[0] += timedelta(seconds=60)  # same handover, lease still valid
        b = client.post("/hybrid/latent/scenarios", json=packet, headers={"Idempotency-Key": "b"})
        assert b.status_code == 200, b.text
        b = b.json()
        assert b["mode"] == "live" and b["knowledge_at"] == b["decision_at"] > a["knowledge_at"]
        assert b["reference_key"] == a["reference_key"] and b["reference_revision"] == 2

        assert client.get(f"/hybrid/cu/desk/{ep}/reference", headers=lease).status_code == 409
        write = client.post(
            f"/hybrid/cu/desk/{ep}/apply", headers=lease, json={"target": "arrival-A12"}
        )
        assert write.status_code == 409, write.text
        view = Ledger(db, lambda: now[0]).view(ep)
        assert view["receipt"] is None and view["attempts"][-1]["status"] == "rejected"
        assert (
            client.get(
                f"/hybrid/cu/tasks/{ep}/comparison-check",
                headers={"X-CU-Viewer": ex["viewer_token"]},
            ).json()["decision_sha256"]
            == task["decision_sha256"]
        )


def test_implicit_and_explicit_work_only_share_one_reference_key(tmp_path: Path) -> None:
    """The key follows the readout the engine retained, not how the request phrased it."""
    if find_spec("hospitalos") is None:
        if os.environ.get("HOSPITALOS_REQUIRE_H4_INTEGRATION"):
            pytest.fail("The real hospitalos engine is required.")
        pytest.skip("Only desk sources installed in this checkout.")
    from datetime import timedelta

    packet = json.loads(
        (Path(__file__).resolve().parents[2] / "web/src/fixtures/shift-plan-demo.json").read_text()
    )["packet"]
    assert packet["bed_turnover"] is not None
    now = [datetime.fromisoformat(packet["origin"]["at"])]
    build = import_module("services.api.hybrid_app").create_app
    app = build(
        clock=lambda: now[0],
        latent_database=tmp_path / "world",
        computer_use_database=tmp_path / "desk",
    )
    with TestClient(app) as client:
        packet["origin"]["hospital_id"] = "cu-demo-work-only"
        packet.update(shift_plan=None, flow_readout=None, generate_plans=False, plans=[])
        implicit = client.post(
            "/hybrid/latent/scenarios", json=packet, headers={"Idempotency-Key": "implicit"}
        )
        assert implicit.status_code == 200, implicit.text
        same = client.post(
            "/hybrid/latent/scenarios",
            json={**packet, "flow_readout": "work_only"},
            headers={"Idempotency-Key": "same-cutoff"},
        )
        assert same.status_code == 200, same.text
        first, resent = implicit.json(), same.json()
        assert first["input_sha256"] != resent["input_sha256"]  # original evidence stays distinct
        for field in ("reference_input_sha256", "reference_key", "reference_revision"):
            assert first[field] == resent[field]
        now[0] += timedelta(seconds=60)
        explicit = client.post(
            "/hybrid/latent/scenarios",
            json={**packet, "flow_readout": "work_only"},
            headers={"Idempotency-Key": "explicit"},
        )
        assert explicit.status_code == 200, explicit.text
        a, b = implicit.json(), explicit.json()
        assert a["flow_readout"] == b["flow_readout"] == "work_only"
        assert a["reference_key"] == b["reference_key"]
        assert b["reference_revision"] == a["reference_revision"] + 1
