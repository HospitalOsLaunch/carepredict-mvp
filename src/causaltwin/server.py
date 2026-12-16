"""HTTP server of the environment, for online RL and agent evaluation (standard library).

    GET  /health                       -> {"status": "ok", "domain": ...}
    GET  /spec                         -> actions, tool schema, objective, scenarios
    POST /reset  {"seed", "scenario"}  -> {"session", "observation", "text", "done"}
    POST /step   {"session", "action" | "tool_call" | "action_index"}
                                       -> {"reward", "done", "total", "observation", "text"}
    POST /preview {"session", "action" | "tool_call" | "action_index", "steps"}
                                       -> projected return and event rates (event layer only,
                                          within the episode's look-ahead budget)
    POST /tool   {"session", "name", "arguments"}
                                       -> per-system tools (systems layer only): read a
                                          system, stage a decision, or `end_period`
    POST /close  {"session"}

`action` is the agent's text (a JSON object of levers, or an index); `tool_call` is a
function call in the chat-completions layout (`agentic.parse_tool_call`). Sessions expire
after `ttl` seconds; at most `max_sessions` live at once.

The server binds to 127.0.0.1 by default. With a token (`CAUSALTWIN_SERVER_TOKEN`), every
request must carry `Authorization: Bearer <token>`. It serves synthetic (augmented)
episodes unless the spec allows row-level export; put it behind an authenticating proxy
before exposing it beyond the machine.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .agentic import parse_tool_call, tool_schema
from .dynamics import EventTwinEnv
from .env import EnvState, TwinEnv
from .systems import SystemsEnv, ToolSession, system_tools

STATUS = "PROTOTYPE_UNVALIDATED"
MAX_BODY = 1 << 20


class EnvService:
    """Session logic, independent of the transport (tested without sockets)."""

    def __init__(
        self, envs: Sequence[TwinEnv], max_sessions: int = 256, ttl: float = 3600.0
    ) -> None:
        if not envs:
            raise ValueError("at least one environment")
        self.envs = {e.scenario_name: e for e in envs}
        self.default = envs[0].scenario_name
        self.max_sessions, self.ttl = max_sessions, ttl
        self.sessions: dict[str, tuple[str, EnvState, float]] = {}
        self.staged: dict[str, dict[str, float]] = {}  # per session, decisions staged by /tool
        self.lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for sid in [s for s, (_, _, seen) in self.sessions.items() if now - seen > self.ttl]:
            del self.sessions[sid]
            self.staged.pop(sid, None)

    def spec(self) -> dict[str, Any]:
        env = self.envs[self.default]
        out = {
            "domain": env.name,
            "status": STATUS,
            "actions": [env.action_label(a) for a in range(len(env.action_table))],
            "tool": tool_schema(env),
            "objective": [vars(t) for t in env.spec.objective.terms],
            "scenarios": sorted(self.envs),
            "generation": env.info(),
        }
        if isinstance(env, SystemsEnv):
            out["system_tools"] = system_tools(env)
        return out

    def handle(self, method: str, path: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            return self._handle(method, path, body)
        except (KeyError, ValueError, TypeError) as exc:
            return 400, {"error": str(exc)}
        except RuntimeError as exc:
            return 409, {"error": str(exc)}

    def _handle(
        self, method: str, path: str, body: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/health":
            return 200, {"status": "ok", "domain": self.envs[self.default].name}
        if method == "GET" and path == "/spec":
            return 200, self.spec()
        if method != "POST":
            return 404, {"error": f"no route {method} {path}"}
        now = time.monotonic()
        with self.lock:
            self._expire(now)
            if path == "/reset":
                scenario = str(body.get("scenario") or self.default)
                if scenario not in self.envs:
                    return 400, {"error": f"unknown scenario {scenario!r}"}
                if len(self.sessions) >= self.max_sessions:
                    return 429, {"error": "too many open sessions"}
                env = self.envs[scenario]
                seed = int(body.get("seed", uuid.uuid4().int % 2**31))
                state = env.reset(seed)
                sid = uuid.uuid4().hex
                self.sessions[sid] = (scenario, state, now)
                return 200, {
                    "session": sid,
                    "scenario": scenario,
                    "observation": env.observe(state),
                    "text": env.render(state),
                    "done": env.done(state),
                }
            sid = str(body.get("session", ""))
            if sid not in self.sessions:
                return 404, {"error": "unknown or expired session"}
            scenario, state, _ = self.sessions[sid]
            env = self.envs[scenario]
            if path == "/close":
                del self.sessions[sid]
                self.staged.pop(sid, None)
                return 200, {"closed": sid, "total": state.total}
            if path == "/tool":
                if not isinstance(env, SystemsEnv):
                    return 404, {"error": "this environment has no systems"}
                session = ToolSession(env, state, self.staged.setdefault(sid, {}))
                result = session.call(str(body["name"]), body.get("arguments"))
                self.sessions[sid] = (scenario, state, now)
                if "reward" in result:
                    result["total"] = state.total
                return 200, result
            if path not in ("/step", "/preview"):
                return 404, {"error": f"no route {method} {path}"}
            if env.done(state):
                return 409, {"error": "episode finished", "total": state.total}
            if "tool_call" in body:
                action = parse_tool_call(env, body["tool_call"], state)
            elif "action_index" in body:
                action = int(body["action_index"])
                if not 0 <= action < len(env.action_table):
                    raise ValueError(f"action_index {action} out of range")
            else:
                action = env.parse_action(str(body["action"]), state)
            if path == "/preview":
                if not isinstance(env, EventTwinEnv):
                    return 404, {"error": "this environment has no look-ahead (no dynamics)"}
                steps = body.get("steps")
                result = env.preview(state, action, None if steps is None else int(steps))
                self.sessions[sid] = (scenario, state, now)
                return 200, result
            reward = env.step(state, action)
            self.staged.pop(sid, None)
            self.sessions[sid] = (scenario, state, now)
            done = env.done(state)
            return 200, {
                "reward": reward,
                "action": env.action_label(action),
                "done": done,
                "total": state.total,
                "observation": None if done else env.observe(state),
                "text": None if done else env.render(state),
            }


def make_server(
    service: EnvService, host: str = "127.0.0.1", port: int = 8765, token: str = ""
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "causaltwin"

        def _reply(self, status: int, payload: Mapping[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if not token:
                return True
            given = self.headers.get("Authorization", "")
            return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

        def _dispatch(self, method: str) -> None:
            if not self._authorized():
                self._reply(401, {"error": "missing or wrong bearer token"})
                return
            body: dict[str, Any] = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > MAX_BODY:
                    self._reply(413, {"error": "body too large"})
                    return
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    self._reply(400, {"error": "body is not JSON"})
                    return
                if not isinstance(body, dict):
                    self._reply(400, {"error": "body must be a JSON object"})
                    return
            status, payload = service.handle(method, self.path.split("?")[0], body)
            self._reply(status, payload)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), Handler)
