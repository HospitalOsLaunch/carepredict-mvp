from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient
from test_shared_decisions import change, proposal
from test_site_isolation import store

from services.api.hybrid_app import create_app
from services.api.site_access import Accounts, permitted
from services.site_storage import SiteStorage

URL = "/hybrid/decisions"


def test_site_account_lifecycle_and_attribution(tmp_path: Path) -> None:
    accounts = Accounts(SiteStorage.open(tmp_path, "A"))
    app = create_app(
        store("A"), lambda: datetime(2026, 10, 24, 6, 31, tzinfo=UTC), site_root=tmp_path
    )
    with TestClient(app) as client:
        assert client.get(URL).status_code == 401
        assert client.get("/openapi.json").status_code == 404
        operator = ("alice", accounts.issue("alice", "Alice", "operator"))
        reader = ("bob", accounts.issue("bob", "Bob", "reader"))
        machine = ("feed", accounts.issue("feed", "Flux", "integration"))
        assert client.get(URL, auth=machine).status_code == 403
        assert not client.get(URL, auth=reader).json()["canDecide"]
        identity = client.get(URL + "?since=0", auth=operator).json()
        assert identity["canDecide"]
        actor = identity["person"]
        assert actor["name"] == "Alice"
        row = proposal()
        row["events"].append({"type": "validated", "at": row["proposedAt"], "by": actor})
        msg = change(0, row)
        assert client.post(URL, json=msg, auth=reader).status_code == 403
        assert client.post(URL, json=msg, auth=operator).status_code == 403
        msg["actor"] = actor
        assert client.post(URL, json=msg, auth=operator).status_code == 200
        assert client.get(URL, auth=reader).json()["records"][0]["events"][-1]["by"] == actor
        assert client.post("/hybrid/latent/outcome", json={}, auth=operator).status_code == 403
        assert client.post("/hybrid/latent/outcome", json={}, auth=machine).status_code == 422
        assert client.post("/hybrid/shadow", json={}, auth=reader).status_code == 403
        rotated = ("alice", accounts.issue("alice", "Alice", "reader", replace=True))
        assert client.get(URL, auth=rotated).json()["person"]["id"] == actor["id"]
        assert client.get(URL, auth=operator).status_code == 401
        assert client.post(URL, json=msg, auth=rotated).status_code == 403
        accounts.path("alice").unlink()
        assert client.get(URL, auth=rotated).status_code == 401
        new = ("alice", accounts.issue("alice", "Autre personne", "operator"))
        assert client.get(URL, auth=new).json()["person"]["id"] != actor["id"]


def test_site_binding_and_default_deny(tmp_path: Path) -> None:
    a = Accounts(SiteStorage.open(tmp_path, "A"))
    b = Accounts(SiteStorage.open(tmp_path, "B"))
    auth = ("same", a.issue("same", "Alice", "operator"))
    b.path("same").parent.mkdir()
    b.path("same").write_bytes(a.path("same").read_bytes())
    with TestClient(create_app(store("B"), site_root=tmp_path)) as client:
        assert client.get(URL, auth=auth).status_code == 401
        b.path("same").write_text("{}")
        assert client.get(URL, auth=auth).status_code == 503
    assert not permitted("operator", "POST", "/future")
    assert not permitted("reader", "GET", "/future")


def test_login_and_demo_use_separate_stores(tmp_path: Path) -> None:
    accounts = Accounts(SiteStorage.open(tmp_path, "A"))
    auth = ("alice", accounts.issue("alice", "Alice", "operator"))
    with TestClient(create_app(store("A"), site_root=tmp_path)) as client:
        challenge = client.get("/login")
        assert challenge.status_code == 401
        assert challenge.headers["www-authenticate"].startswith("Basic ")
        assert client.get("/login", auth=auth, follow_redirects=False).status_code == 303
        actor = client.get(URL, auth=auth).json()["person"]
        assert (
            client.post(URL, auth=auth, json={**change(0, proposal()), "actor": actor}).status_code
            == 200
        )
    with TestClient(create_app(store("A"), site_root=tmp_path, synthetic_site_demo=True)) as demo:
        assert demo.get(URL).json()["records"] == []
