from __future__ import annotations

import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_integrated_dynamics import ORIGIN, request_body
from test_shared_decisions import change, proposal

from hospitalos.hybrid.live_models import LivePolicy
from hospitalos.hybrid.live_store import LiveStore
from scripts.latent_flow_benchmark import make_requests, meter
from services.api.hybrid_app import create_app, create_computer_use_app
from services.api.site_access import Accounts
from services.site_storage import SiteStorage


def store(site: str) -> LiveStore:
    return LiveStore(LivePolicy(hospital_id=site, unit_id="A", sources=("test",)))


def test_same_local_ids_and_separate_observations(tmp_path: Path) -> None:
    passwords = {
        site: Accounts(SiteStorage.open(tmp_path, site)).issue("alice", "Alice", "operator")
        for site in ("test", "other")
    }

    def client(site: str) -> TestClient:
        result = TestClient(create_app(store(site), lambda: ORIGIN, site_root=tmp_path))
        result.auth = ("alice", passwords[site])
        return result

    path = "/hybrid/decisions"
    with client("test") as a, client("other") as b:
        for site, c in [("test", a), ("other", b)]:
            assert c.get("/health").json()["hospital_id"] == site
            row = proposal()
            row["title"] = site
            c.post(
                path, json={**change(0, row, site=site), "actor": c.get(path).json()["person"]}
            ).raise_for_status()
        body = request_body()
        endpoint = "/hybrid/dynamics/shadow"
        a.post(endpoint, json=body).raise_for_status()
        assert b.post(endpoint, json=body).status_code == 409
        mixed = deepcopy(body)
        mixed["history"][0]["hospital_id"] = "other"
        assert a.post(endpoint, json=mixed).status_code == 409
        assert len(a.get("/hybrid/dynamics/monitor").json()) == 1
        assert b.get("/hybrid/dynamics/monitor").json() == []
        assert b.post("/hybrid/plan", json=body["hybrid"]).status_code == 409
    for site in ("test", "other"):
        with client(site) as restarted:
            assert [r["title"] for r in restarted.get(path).json()["records"]] == [site]
    with pytest.raises(ValueError):
        create_app(store("test"), site_root=tmp_path, latent_database=tmp_path / "shared")


def test_learning_and_archives_stay_local(tmp_path: Path) -> None:
    req = make_requests(181, 1, 87)[0]
    packet = req.model_dump(mode="json")
    site = req.origin.hospital_id
    other = "other"
    at = req.origin.at

    def clock() -> datetime:
        return at

    feeds: dict[str, tuple[str, str]] = {}

    def client(name: str) -> TestClient:
        accounts = Accounts(SiteStorage.open(tmp_path, name))
        feeds[name] = ("feed", accounts.issue("feed", "Flux", "integration"))
        result = TestClient(create_app(store(name), clock, site_root=tmp_path))
        result.auth = ("alice", accounts.issue("alice", "Alice", "operator"))
        return result

    endpoint = "/hybrid/latent/scenarios"
    headers = {"Idempotency-Key": "same-local-key"}
    second = deepcopy(packet)
    second["origin"]["hospital_id"] = other
    with client(site) as a, client(other) as b:
        one = a.post(endpoint, json=packet, headers=headers)
        two = b.post(endpoint, json=second, headers=headers)
        one.raise_for_status()
        two.raise_for_status()
        fid = one.json()["forecast_id"]
        assert fid != two.json()["forecast_id"]
        assert b.get(endpoint + "/" + fid).status_code == 404
        assert b.post(endpoint, json=packet, headers=headers).status_code == 409
        factual = {"origin": packet["origin"], "action": []}
        label = a.post("/hybrid/latent/forecast", json=factual).json()["forecast_id"]
        trajectory, _ = meter(req, (), 17)
        at += timedelta(hours=4)
        outcome = {
            "forecast_id": label,
            "executed": factual,
            "available_at": at.isoformat(),
            "trajectory": [
                {w.id: line[i, :3].tolist() for i, w in enumerate(req.origin.wards)}
                for line in trajectory
            ],
        }
        assert b.post("/hybrid/latent/outcome", json=outcome, auth=feeds[other]).status_code == 409
        assert (
            a.post("/hybrid/latent/outcome", json=outcome, auth=feeds[site]).json()["model_version"]
            == 1
        )
    for name, expected in [(site, [(site, 1)]), (other, [])]:
        with closing(sqlite3.connect(SiteStorage.open(tmp_path, name).database("world"))) as db:
            assert db.execute("SELECT hospital_id,version FROM local_models").fetchall() == expected


def test_workshops_have_dedicated_ledgers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSPITALOS_SITE_ROOT", str(tmp_path))
    monkeypatch.setenv("HOSPITALOS_CU_DB", str(tmp_path / "shared"))
    for site in ("A", "B"):
        monkeypatch.setenv("HOSPITALOS_SITE_ID", site)
        with TestClient(create_computer_use_app()) as c:
            assert c.get("/hybrid/cu/site").json()["hospital_id"] == site
            c.post("/hybrid/cu/exercises").raise_for_status()
        with closing(sqlite3.connect(SiteStorage.configured().database("exercise-ledger"))) as db:
            assert db.execute("SELECT count(*) FROM exercises").fetchone() == (1,)
    assert not (tmp_path / "shared").exists()


def test_worker_checks_configured_workshop(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO
    from unittest.mock import Mock

    from services.cu_sandbox.worker import PlaywrightDesk

    opener = Mock()
    opener.open.side_effect = lambda *_a, **_kw: BytesIO(
        b'{"hospital_id":"A","scope":"synthetic_desk_only"}'
    )
    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: opener)
    desk = PlaywrightDesk("http://127.0.0.1:8000")
    desk.check_site("A")
    with pytest.raises(ValueError, match="établissement"):
        desk.check_site("B")
