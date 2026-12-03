"""Qwen's HTTP contract, exercised with synthetic pixels and simulated responses."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from typing import Any
from urllib.request import Request

import pytest

from services.cu_research.planner import View
from services.cu_sandbox.controller import Decision, Qwen27B, Snapshot, WorkerMemory
from services.cu_sandbox.ledger import Refused

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4CgAA9wD2pcVpyAAAAABJRU5ErkJggg=="
)
VIEW = View("Annuaire", "Postes disponibles", ("Transport", "Accueil"), PNG)
MEMORY = WorkerMemory("Demander le transport", "Transport", ("Catalogue", "Annuaire"))
INTENT = {"action": "request_transport", "lease": "private-lease", "site": "private-site"}
SNAPSHOT = Snapshot(
    PNG, ("submit",), synthetic_surface=True, action=INTENT["action"], memory=MEMORY
)


class ModelHTTP:
    """Echo the observed stamp unless a test deliberately changes the response."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.model = Qwen27B("http://127.0.0.1:9000", "private-key")
        self.contexts: list[dict[str, Any]] = []
        self.override: dict[str, object] = {}
        self.raw: bytes | None = None
        monkeypatch.setattr(self.model.transport, "open", self.open)

    def open(self, request: Request, timeout: float) -> io.BytesIO:
        assert timeout > 0
        assert request.full_url == "http://127.0.0.1:9000/v1/chat/completions"
        assert request.get_header("Authorization") == "Bearer private-key"
        assert isinstance(request.data, bytes)
        assert b"private-" not in request.data
        parts = json.loads(request.data)["messages"][0]["content"]
        assert base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]) == PNG
        context = json.loads(parts[0]["text"].rsplit("\n", 1)[1])
        self.contexts.append(context)
        if self.raw is not None:
            return io.BytesIO(self.raw)
        decision = {
            "target": context.get("expected", "Transport"),
            "confidence": 0.8,
            "screen_sha256": context["screen_sha256"],
            **self.override,
        }
        reply = {"choices": [{"message": {"content": json.dumps(decision)}}]}
        return io.BytesIO(json.dumps(reply).encode())


def test_navigation_has_visible_options_and_memory_without_an_expected_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = ModelHTTP(monkeypatch)
    assert http.model.navigate(VIEW, MEMORY) == "Transport"
    assert http.contexts[0] == {
        "mode": "navigate",
        "goal": MEMORY.goal,
        "system": MEMORY.system,
        "history": list(MEMORY.history),
        "title": VIEW.title,
        "text": VIEW.text,
        "links": list(VIEW.links),
        "screen_sha256": http.contexts[0]["screen_sha256"],
    }


def test_write_keeps_approved_control_and_png_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    http = ModelHTTP(monkeypatch)
    assert http.model.choose(SNAPSHOT, INTENT, "submit") == Decision("submit", SNAPSHOT.sha256, 0.8)
    context = http.contexts[0]
    assert context["mode"] == "write"
    assert context["intent"] == {"action": INTENT["action"]}
    assert context["expected"] == "submit"
    assert context["system"] == MEMORY.system
    assert context["history"] == list(MEMORY.history)
    assert context["screen_sha256"] != SNAPSHOT.sha256
    http.override["screen_sha256"] = SNAPSHOT.sha256
    with pytest.raises(Refused):
        http.model.choose(SNAPSHOT, INTENT, "submit")


@pytest.mark.parametrize(
    "memory",
    [
        replace(MEMORY, goal="Retrouver un autre poste"),
        replace(MEMORY, system=None),
        replace(MEMORY, history=()),
    ],
)
def test_identical_pixels_with_changed_memory_refuse_old_reply(
    monkeypatch: pytest.MonkeyPatch, memory: WorkerMemory
) -> None:
    http = ModelHTTP(monkeypatch)
    http.model.navigate(VIEW, MEMORY)
    http.override["screen_sha256"] = http.contexts[0]["screen_sha256"]
    with pytest.raises(Refused):
        http.model.navigate(VIEW, memory)


@pytest.mark.parametrize(
    ("override", "links"),
    [
        ({"confidence": 0.799}, VIEW.links),
        ({"target": ""}, VIEW.links),
        ({"target": "submit"}, VIEW.links),
        ({"target": "Transport"}, ("Transport", "Transport")),
        ({"extra": "other"}, VIEW.links),
    ],
)
def test_navigation_rejects_uncertain_or_non_unique_choices(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, object], links: tuple[str, ...]
) -> None:
    http = ModelHTTP(monkeypatch)
    http.override = override
    with pytest.raises(Refused):
        http.model.navigate(replace(VIEW, links=links), MEMORY)


@pytest.mark.parametrize("raw", [b"x" * 65537, b"{}", b'{"choices":[],"choices":[]}'])
def test_model_response_is_bounded_and_unambiguous(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    http = ModelHTTP(monkeypatch)
    http.raw = raw
    with pytest.raises(Refused):
        http.model.navigate(VIEW, MEMORY)


def test_memory_does_not_authorize_unrecognized_writes_or_unbounded_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = ModelHTTP(monkeypatch)
    with pytest.raises(Refused):
        http.model.choose(replace(SNAPSHOT, synthetic_surface=False), INTENT, "submit")
    with pytest.raises(Refused):
        http.model.choose(SNAPSHOT, INTENT, "other")
    with pytest.raises(Refused):
        http.model.navigate(replace(VIEW, png=b""), MEMORY)
    with pytest.raises(Refused):
        http.model.navigate(replace(VIEW, text="x" * 65536), MEMORY)
    assert http.contexts == []
