from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.decision_journal import register_journal

URL = "/hybrid/decisions"
AT = "2026-10-24T06:30:00Z"
ACTOR = {"id": "a", "name": "Alice", "role": "cadre"}


def client(path: Path, site: str = "A") -> TestClient:
    app = FastAPI()
    register_journal(app, path, site, lambda: datetime(2026, 10, 24, 6, 31, tzinfo=UTC))
    return TestClient(app)


def proposal() -> dict[str, Any]:
    return {
        "id": "p",
        "planId": "plan",
        "unitId": "u",
        "unitName": "U",
        "situation": "test",
        "stateAt": AT,
        "proposedAt": AT,
        "expiresAt": "2026-10-24T06:35:00Z",
        "action": {"kind": "request_transport", "bed_id": "b", "patient_id": "p"},
        "title": "Transport",
        "short": "Transport",
        "rank": 0,
        "deltaRatio": None,
        "horizonEnd": "09:30",
        "why": [],
        "events": [{"at": AT, "type": "proposed", "by": None}],
    }


def change(revision: int, *rows: dict[str, Any], site: str = "A") -> dict[str, Any]:
    return {
        "hospital": site,
        "revision": revision,
        "requestId": str(uuid4()),
        "actor": ACTOR,
        "put": rows,
        "remove": [],
    }


def test_restart_retry_and_sites(tmp_path: Path) -> None:
    db = tmp_path / "journal.sqlite"
    a = client(db)
    msg = change(0, proposal())
    assert a.post(URL, json=msg).status_code == 200
    assert client(db).post(URL, json=msg).json()["revision"] == 1
    assert "records" not in a.get(URL + "?since=1").json()
    b = client(db, "B")
    assert b.get(URL).json()["records"] == []
    assert b.post(URL, json=msg).status_code == 409
    assert b.post(URL, json=change(0, proposal(), site="B")).status_code == 200
    assert len(client(db).get(URL).json()["records"]) == 1


def test_concurrent_decisions_and_undo(tmp_path: Path) -> None:
    db = tmp_path / "journal.sqlite"
    a = client(db)
    a.post(URL, json=change(0, proposal())).raise_for_status()

    def decide(kind: str) -> int:
        row = proposal()
        row["events"].append({"at": AT, "type": kind, "by": ACTOR})
        return int(client(db).post(URL, json=change(1, row)).status_code)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(decide, ["validated", "refused"])) == [200, 409]
    assert a.post(URL, json=change(2, proposal())).json()["revision"] == 3
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM decision_changes").fetchone() == (3,)


def test_atomic_rollback_and_expiry(tmp_path: Path) -> None:
    a = client(tmp_path / "journal.sqlite")
    row = proposal()
    row["expiresAt"] = AT
    a.post(URL, json=change(0, row)).raise_for_status()
    row["events"].append({"at": AT, "type": "validated", "by": ACTOR})
    assert a.post(URL, json=change(1, dict(proposal(), id="second"), row)).status_code == 409
    assert a.get(URL).json()["revision"] == 1
    assert len(a.get(URL).json()["records"]) == 1
    assert a.post(URL, json=change(1, dict(proposal(), sample=True))).status_code == 422
