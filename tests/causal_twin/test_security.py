"""Security of the outputs and of the HTTP server, over real sockets."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from causaltwin import server as srv
from causaltwin.episodes import last_json_object
from causaltwin.export import ExportConfig
from causaltwin.pipeline import Prepared, build, make_envs, write_private
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService, make_server
from causaltwin.table import TableError, read_table

TOKEN = "s" * 32


@pytest.fixture()
def service(retail_prepared: Prepared, retail_twin: CausalTwin) -> EnvService:
    envs = make_envs(retail_twin, retail_prepared.panel, ExportConfig(horizon=4))
    return EnvService(envs, max_sessions=8)


@pytest.fixture()
def running(service: EnvService) -> Iterator[tuple[int, EnvService]]:
    server = make_server(service, port=0, token=TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], service
    finally:
        server.shutdown()
        server.server_close()


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    auth: bool = True,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    sent = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
    if body is not None:
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    conn.request(method, path, body=body, headers=sent)
    response = conn.getresponse()
    payload = json.loads(response.read() or b"{}")
    out = response.status, {k.lower(): v for k, v in response.getheaders()}, payload
    conn.close()
    return out


def _raw(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def test_start_up_refusals(service: EnvService) -> None:
    with pytest.raises(ValueError, match="at least"):
        make_server(service, port=0, token="short")
    with pytest.raises(PermissionError, match="without a token"):
        make_server(service, host="0.0.0.0", port=0)  # noqa: S104 - refused before binding
    assert srv.is_loopback("127.0.0.1") and srv.is_loopback("::1")
    assert srv.is_loopback("localhost") and not srv.is_loopback("10.0.0.1")
    assert srv._host_name("[::1]:8080") == "::1" and srv._host_name("LocalHost:1") == "localhost"
    assert srv._host_name("evil.example") == "evil.example"


def test_requests_are_authenticated_and_browsers_refused(running: tuple[int, Any]) -> None:
    port, _ = running
    status, headers, payload = _request(port, "GET", "/health")
    assert status == 200 and payload["status"] == "ok"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]
    assert "python" not in headers["server"].lower()
    assert _request(port, "GET", "/health", auth=False)[0] == 401
    wrong = {"Authorization": "Bearer " + "x" * 32}
    assert _request(port, "GET", "/health", headers=wrong, auth=False)[0] == 401
    origin = {"Origin": "https://evil.example"}
    assert _request(port, "GET", "/health", headers=origin)[0] == 403
    rebinding = {"Host": "evil.example:80"}
    assert _request(port, "GET", "/health", headers=rebinding)[0] == 403
    plain = {"Content-Type": "text/plain"}  # what a cross-site form can send
    assert _request(port, "POST", "/reset", b"{}", headers=plain)[0] == 415


def test_bodies_are_bounded_and_strictly_parsed(running: tuple[int, Any]) -> None:
    port, _ = running
    head = (
        f"POST /reset HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        "Content-Type: application/json\r\n"
    )
    for extra, code in (
        ("Content-Length: -5\r\n", b" 400 "),
        ("Content-Length: abc\r\n", b" 400 "),
        (f"Content-Length: {srv.MAX_BODY + 1}\r\n", b" 413 "),
        ("Transfer-Encoding: chunked\r\n", b" 411 "),
    ):
        answer = _raw(port, (head + extra + "Connection: close\r\n\r\n").encode())
        assert code in answer.split(b"\r\n", 1)[0], extra
    assert _request(port, "POST", "/reset", b"not json")[0] == 400
    assert _request(port, "POST", "/reset", b"[1, 2]")[0] == 400
    assert _request(port, "POST", "/reset", b"[" * 100_000 + b"]" * 100_000)[0] == 400
    status, _, payload = _request(port, "POST", "/reset", json.dumps({"seed": 3}).encode())
    assert status == 200 and len(payload["session"]) == 32


def test_unexpected_errors_answer_500_without_details(
    running: tuple[int, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    port, service = running

    def boom(*args: Any) -> Any:
        raise AttributeError("secret internal detail")

    monkeypatch.setattr(service, "handle", boom)
    status, _, payload = _request(port, "GET", "/health")
    assert status == 500 and payload == {"error": "internal error"}
    assert "secret internal detail" in capsys.readouterr().err  # for the operator only


def test_sessions_run_concurrently(service: EnvService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "SESSION_WAIT", 0.2)
    a = service.handle("POST", "/reset", {"seed": 1})[1]["session"]
    b = service.handle("POST", "/reset", {"seed": 2})[1]["session"]
    held = service.sessions[a].lock
    held.acquire()  # session a is busy (a long look-ahead, say)
    try:
        started = time.monotonic()
        assert service.handle("POST", "/step", {"session": b, "action_index": 0})[0] == 200
        assert service.handle("GET", "/health", {})[0] == 200
        assert time.monotonic() - started < 0.2  # neither waited for session a
        status, out = service.handle("POST", "/step", {"session": a, "action_index": 0})
        assert status == 409 and out["error"] == "session busy"
    finally:
        held.release()
    assert service.handle("POST", "/step", {"session": a, "action_index": 0})[0] == 200
    assert service.handle("POST", "/close", {"session": a})[0] == 200
    assert service.handle("POST", "/step", {"session": a, "action_index": 0})[0] == 404


def test_connections_are_bounded(service: EnvService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "SOCKET_TIMEOUT", 1.0)
    server = make_server(service, port=0, token=TOKEN, max_connections=1)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        idle = socket.create_connection(("127.0.0.1", port), timeout=5)  # holds the only slot
        time.sleep(0.3)
        with pytest.raises((ConnectionError, http.client.HTTPException, OSError)):
            _request(port, "GET", "/health")
        idle.close()
        deadline = time.monotonic() + 5
        while True:  # the slot comes back once the idle connection is gone
            try:
                assert _request(port, "GET", "/health")[0] == 200
                break
            except (ConnectionError, http.client.HTTPException, OSError):
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_private_files_are_owner_only(retail_prepared: Prepared, tmp_path: Path) -> None:
    build(retail_prepared, tmp_path)
    private = tmp_path / "private"
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    assert stat.S_IMODE((private / "owner_lookup.json").stat().st_mode) == 0o600
    loose = tmp_path / "other" / "x.json"
    loose.parent.mkdir()
    loose.write_text("{}")
    loose.chmod(0o644)
    write_private(loose, "{}")  # an existing file is tightened too
    assert stat.S_IMODE(loose.stat().st_mode) == 0o600


def test_sqlite_names_and_paths(tmp_path: Path) -> None:
    db = tmp_path / "odd?name#.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE sales (store TEXT, units REAL)")
        connection.execute("INSERT INTO sales VALUES ('a', 1.0)")
    assert read_table(db, table="sales").n_rows == 1  # a name with URI characters still opens
    with pytest.raises(TableError, match="invalid table name"):
        read_table(db, table="sales; DROP TABLE sales")
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        read_table(db, query="DELETE FROM sales")  # read-only connection
    assert read_table(db, table="sales").n_rows == 1


def test_model_reply_parsing_is_bounded() -> None:
    assert last_json_object('note {"a": 1} then {"price": 9}') == {"price": 9}
    hostile = '{"x": "' + "{" * 200_000  # every brace opens an unterminated string
    started = time.monotonic()
    assert last_json_object(hostile) is None
    assert time.monotonic() - started < 5.0
