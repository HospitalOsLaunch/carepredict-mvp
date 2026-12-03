"""Contract tests for the optional local model transport; the responder has no model weights."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any

import pytest

from services.cu_research.planner import Choice, Memory, View
from services.cu_research.vision import LocalVision
from services.cu_sandbox.ledger import Refused

# A tiny, real PNG, kept inline to make this transport test independent of Chromium.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4CgAA9wD2pcVpyAAAAABJRU5ErkJggg=="
)
_VIEW = View("Annuaire", "Point de rendez-vous : Quai bleu", ("Circuit C34", "Accueil"), _PNG)
_MEMORY = Memory("C34", ("Transports", "Bon T07", "Accueil"))
_GOAL = "Trouver le point de rendez-vous du bon T07."
Responder = Callable[[dict[str, Any]], tuple[int, bytes]]


@contextmanager
def local_service(respond: Responder) -> Iterator[tuple[str, list[str]]]:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            paths.append(self.path)
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, body = respond(request)
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/redirect-target")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", paths
        finally:
            server.shutdown()
            thread.join()


def decision_response(changes: dict[str, Any]) -> Responder:
    def respond(payload: dict[str, Any]) -> tuple[int, bytes]:
        observed = json.loads(payload["messages"][1]["content"][0]["text"])
        decision = {
            "kind": "follow",
            "value": "Circuit C34",
            "observation_sha256": observed["observation_sha256"],
            **changes,
        }
        reply = {"choices": [{"message": {"content": json.dumps(decision)}}]}
        return 200, json.dumps(reply).encode()

    return respond


def test_sends_current_view_goal_and_memory_to_the_literal_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def respond(payload: dict[str, Any]) -> tuple[int, bytes]:
        seen.append(payload)
        return decision_response({})(payload)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with local_service(respond) as (origin, paths):
        policy = LocalVision(origin, "local-model")
        assert paths == []
        assert policy(_GOAL, "T07", _VIEW, _MEMORY) == Choice("follow", "Circuit C34")
    assert paths == ["/v1/chat/completions"]
    assert seen[0]["model"] == "local-model"
    parts = seen[0]["messages"][1]["content"]
    context = json.loads(parts[0]["text"])
    assert context == {
        "goal": _GOAL,
        "subject": "T07",
        "screen": {"title": _VIEW.title, "text": _VIEW.text, "links": list(_VIEW.links)},
        "memory": {"circuit": "C34", "history": list(_MEMORY.history)},
        "screen_sha256": hashlib.sha256(_PNG).hexdigest(),
        "observation_sha256": context["observation_sha256"],
    }
    assert base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]) == _PNG


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.test",
        "http://localhost",
        "http://127.0.0.1:9000/v1",
        "http://127.0.0.1?query",
        "http://127.0.0.1#fragment",
        "http://user:pass@127.0.0.1",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:0",
        "file:///tmp/server",
    ],
)
def test_refuses_any_nonliteral_or_ambiguous_origin(origin: str) -> None:
    with pytest.raises(ValueError):
        LocalVision(origin, "local-model")


@pytest.mark.parametrize(
    ("changes", "view"),
    [
        ({"kind": "write"}, _VIEW),
        ({"value": "Publier"}, _VIEW),
        ({"observation_sha256": "0" * 64}, _VIEW),
        ({"kind": "answer", "value": "Quai rose"}, _VIEW),
        ({"kind": "follow", "url": "https://example.test"}, _VIEW),
        ({"kind": "stop", "value": "inattendu"}, _VIEW),
        ({}, View("Annuaire", "", ("Circuit C34", "Circuit C34"), _PNG)),
    ],
)
def test_model_cannot_expand_its_actions_or_reuse_a_stale_response(
    changes: dict[str, Any], view: View
) -> None:
    with local_service(decision_response(changes)) as (origin, _), pytest.raises(Refused):
        LocalVision(origin, "local-model")(_GOAL, "T07", view, _MEMORY)


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [("answer", "Quai bleu", Choice("answer", "Quai bleu")), ("stop", "", Choice("stop", ""))],
)
def test_constrained_terminal_choices(kind: str, value: str, expected: Choice) -> None:
    with local_service(decision_response({"kind": kind, "value": value})) as (origin, _):
        assert LocalVision(origin, "local-model")(_GOAL, "T07", _VIEW, _MEMORY) == expected


def test_refuses_bad_image_before_contacting_peer() -> None:
    with local_service(decision_response({})) as (origin, paths), pytest.raises(Refused):
        LocalVision(origin, "model")(_GOAL, "T07", View("a", "b", (), b"html"), _MEMORY)
    assert paths == []


@pytest.mark.parametrize(("status", "body"), [(307, b""), (200, b"a" * 32769), (200, b"{}")])
def test_bad_delivery_fails_closed(status: int, body: bytes) -> None:
    with local_service(lambda _: (status, body)) as (origin, paths), pytest.raises(Refused):
        LocalVision(origin, "model")(_GOAL, "T07", _VIEW, _MEMORY)
    assert paths == ["/v1/chat/completions"]
