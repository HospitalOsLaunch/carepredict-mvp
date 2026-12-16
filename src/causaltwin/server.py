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
    POST /close  {"session"}               -> {"closed", "total", "checks"}

With invariants and milestones (spec section `checks`), the step that ends the episode and
/close also carry `checks`: violations per invariant, penalties, failure, the period each
milestone was reached and the graded return, the input of the exported grader
(`episode_grader.py`). It is for the grading harness; the agent's own view is `observation`
and `text`.

Several agents (spec section `multiagent`, `multiagent.py`):

    POST /multi/reset   {"seed", "scenario"}
                                       -> {"session", "agents": {name: {"observation", "text"}}}
    POST /multi/observe {"session", "agent"}
                                       -> that agent's view
    POST /multi/step    {"session", "decisions": {agent: {lever: level}},
                         "messages": {agent: [{"to", "text"}]}}
                                       -> team and agent rewards, arbitrations, every agent's
                                          next view

Each view is what one agent may see: the client routes it to that agent only (partial
observability is the client's to keep). A multi-agent session refuses the single-agent
routes, and the other way round.

`action` is the agent's text (a JSON object of levers, or an index); `tool_call` is a
function call in the chat-completions layout (`agentic.parse_tool_call`). Sessions expire
after `ttl` seconds; at most `max_sessions` live at once.

Security, by default:

- binds to 127.0.0.1; on any other address the server refuses to start without a token
  (`CAUSALTWIN_SERVER_TOKEN`, at least `MIN_TOKEN` characters), unless explicitly allowed;
  with a token every request carries `Authorization: Bearer <token>`, compared in constant
  time;
- browsers cannot drive it: a POST must be `Content-Type: application/json` (a cross-site
  form or `fetch` then needs a CORS preflight, which is never granted), a request carrying an
  `Origin` header is refused, and on a loopback address the `Host` header must name the
  loopback (DNS rebinding);
- bounded resources: body size (`MAX_BODY`), a strictly parsed `Content-Length`, a socket
  timeout, at most `max_connections` connections handled at once, sessions limited in number
  and age; each session has its own lock, so a long look-ahead never blocks other sessions;
- answers carry `nosniff`, `no-store` and a deny-all content security policy; the server
  banner hides the Python version; an unexpected error answers 500 without details (the
  traceback goes to the server's standard error only).

It serves synthetic (augmented) episodes unless the spec allows row-level export; put it
behind an authenticating TLS proxy before exposing it beyond the machine.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import socket
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .agentic import parse_tool_call, tool_schema
from .dynamics import EventTwinEnv
from .env import EnvState, TwinEnv
from .multiagent import MultiAgentEnv, MultiState
from .systems import SystemsEnv, ToolSession, system_tools

STATUS = "PROTOTYPE_UNVALIDATED"
MAX_BODY = 1 << 20
MIN_TOKEN = 24
SOCKET_TIMEOUT = 30.0
SESSION_WAIT = 60.0  # seconds a request waits for its session's lock
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


@dataclass
class Session:
    scenario: str
    state: EnvState
    seen: float
    staged: dict[str, float] = field(default_factory=dict)  # decisions staged by /tool
    multi: MultiState | None = None  # a multi-agent session (/multi/*)
    lock: threading.Lock = field(default_factory=threading.Lock)


class EnvService:
    """Session logic, independent of the transport (tested without sockets).

    The service lock guards the session table only; a session's own lock serializes the
    requests of that session, so sessions run concurrently."""

    def __init__(
        self, envs: Sequence[TwinEnv], max_sessions: int = 256, ttl: float = 3600.0
    ) -> None:
        if not envs:
            raise ValueError("at least one environment")
        self.envs = {e.scenario_name: e for e in envs}
        self.default = envs[0].scenario_name
        self.multi = {
            name: MultiAgentEnv(e)
            for name, e in self.envs.items()
            if isinstance(e, EventTwinEnv) and e.spec.multiagent.active
        }
        self.max_sessions, self.ttl = max_sessions, ttl
        self.sessions: dict[str, Session] = {}
        self.pending = 0  # resets under way, counted against max_sessions
        self.lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for sid in [s for s, x in self.sessions.items() if now - x.seen > self.ttl]:
            del self.sessions[sid]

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
        if self.default in self.multi:
            info = self.multi[self.default].info()
            out["multiagent"] = {k: v for k, v in info.items() if k != "environment"}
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
        if method != "POST" or path not in ROUTES:
            return 404, {"error": f"no route {method} {path}"}
        if path in ("/reset", "/multi/reset"):
            return self._reset(body, multi=path == "/multi/reset")
        sid = str(body.get("session", ""))
        now = time.monotonic()
        with self.lock:
            self._expire(now)
            session = self.sessions.get(sid)
            if session is None:
                return 404, {"error": "unknown or expired session"}
            session.seen = now
            if path == "/close":
                del self.sessions[sid]
                out: dict[str, Any] = {"closed": sid, "total": session.state.total}
                if session.multi is not None:
                    out["totals"] = dict(session.multi.totals)
                checks = self._checks(session)
                if checks is not None:
                    out["checks"] = checks
                return 200, out
        if not session.lock.acquire(timeout=SESSION_WAIT):
            return 409, {"error": "session busy"}
        try:
            return self._act(path, session, body)
        finally:
            session.lock.release()

    def _reset(self, body: Mapping[str, Any], multi: bool = False) -> tuple[int, dict[str, Any]]:
        scenario = str(body.get("scenario") or self.default)
        if scenario not in self.envs:
            return 400, {"error": f"unknown scenario {scenario!r}"}
        if multi and scenario not in self.multi:
            return 404, {"error": "this environment has no multiagent section"}
        env = self.envs[scenario]
        seed = int(body.get("seed", uuid.uuid4().int % 2**31))
        with self.lock:  # reserve a place: the reset itself runs outside the service lock
            self._expire(time.monotonic())
            if len(self.sessions) + self.pending >= self.max_sessions:
                return 429, {"error": "too many open sessions"}
            self.pending += 1
        try:
            mstate = self.multi[scenario].reset(seed) if multi else None
            state = mstate.inner if mstate is not None else env.reset(seed)
        finally:
            with self.lock:
                self.pending -= 1
        sid = uuid.uuid4().hex
        with self.lock:
            self.sessions[sid] = Session(scenario, state, time.monotonic(), multi=mstate)
        if mstate is not None:
            return 200, {
                "session": sid,
                "scenario": scenario,
                "agents": self._views(scenario, mstate),
                "done": env.done(state),
            }
        return 200, {
            "session": sid,
            "scenario": scenario,
            "observation": env.observe(state),
            "text": env.render(state),
            "done": env.done(state),
        }

    def _act(
        self, path: str, session: Session, body: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        env, state = self.envs[session.scenario], session.state
        if path.startswith("/multi/"):
            return self._multi(path, session, body)
        if session.multi is not None:
            return 409, {"error": "a multi-agent session: use /multi/step"}
        if path == "/tool":
            if not isinstance(env, SystemsEnv):
                return 404, {"error": "this environment has no systems"}
            result = ToolSession(env, state, session.staged).call(
                str(body["name"]), body.get("arguments")
            )
            if "reward" in result:
                result["total"] = state.total
                if env.done(state) and env.check_summary(state) is not None:
                    result["checks"] = env.check_summary(state)
            return 200, result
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
            return 200, env.preview(state, action, None if steps is None else int(steps))
        reward = env.step(state, action)
        session.staged.clear()  # a plain step drops what /tool had staged
        done = env.done(state)
        out = {
            "reward": reward,
            "action": env.action_label(action),
            "done": done,
            "total": state.total,
            "observation": None if done else env.observe(state),
            "text": None if done else env.render(state),
        }
        checks = self._checks(session) if done else None
        if checks is not None:
            out["checks"] = checks
        return 200, out

    def _checks(self, session: Session) -> dict[str, Any] | None:
        """The grader's summary of the episode (None without invariants or milestones)."""
        env = self.envs[session.scenario]
        return env.check_summary(session.state) if isinstance(env, EventTwinEnv) else None

    def _views(self, scenario: str, state: MultiState) -> dict[str, dict[str, Any]]:
        menv = self.multi[scenario]
        return {
            n: {"observation": menv.observe(state, n), "text": menv.render(state, n)}
            for n in menv.order
        }

    def _multi(
        self, path: str, session: Session, body: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        state = session.multi
        if state is None:
            return 409, {"error": "a single-agent session: use /step"}
        menv = self.multi[session.scenario]
        if path == "/multi/observe":
            agent = str(body["agent"])
            if agent not in menv.agents:
                raise ValueError(f"unknown agent {agent!r}")
            return 200, {
                "observation": menv.observe(state, agent),
                "text": menv.render(state, agent),
            }
        if menv.done(state):
            return 409, {"error": "episode finished", "total": state.inner.total}
        decisions = body.get("decisions") or {}
        messages = body.get("messages") or {}
        if not isinstance(decisions, Mapping) or not all(
            isinstance(v, Mapping) for v in decisions.values()
        ):
            raise ValueError("decisions must map each agent to an object of lever levels")
        if not isinstance(messages, Mapping):
            raise ValueError("messages must map each agent to a list of messages")
        team, rewards = menv.step(state, decisions, messages)
        entry = state.log[-1]
        done = menv.done(state)
        out = {
            "team_reward": team,
            "rewards": rewards,
            "action": entry["action"],
            "overrides": entry["overrides"],
            "done": done,
            "total": state.inner.total,
            "totals": dict(state.totals),
            "agents": None if done else self._views(session.scenario, state),
        }
        checks = self._checks(session) if done else None
        if checks is not None:
            out["checks"] = checks
        return 200, out


ROUTES = (
    "/reset",
    "/step",
    "/preview",
    "/tool",
    "/close",
    "/multi/reset",
    "/multi/observe",
    "/multi/step",
)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_name(header: str) -> str:
    """The host of a `Host` header, without its port ("[::1]:80" -> "::1")."""
    header = header.strip().lower()
    if header.startswith("["):
        return header[1 : header.find("]")] if "]" in header else header
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


class _BoundedServer(ThreadingHTTPServer):
    """At most `max_connections` requests handled at once; more are closed at once."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any, max_connections: int) -> None:
        self.slots = threading.BoundedSemaphore(max_connections)
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(
    service: EnvService,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str = "",
    allow_no_token: bool = False,
    max_connections: int = 64,
) -> ThreadingHTTPServer:
    if token and len(token) < MIN_TOKEN:
        raise ValueError(f"the server token must have at least {MIN_TOKEN} characters")
    loopback = is_loopback(host)
    if not token and not loopback and not allow_no_token:
        raise PermissionError(
            f"refusing to serve on {host} without a token: set CAUSALTWIN_SERVER_TOKEN "
            "(or allow it explicitly behind an authenticating proxy)"
        )
    expected = f"Bearer {token}".encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "causaltwin"
        sys_version = ""
        timeout = SOCKET_TIMEOUT

        def _reply(self, status: int, payload: Mapping[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _refusal(self, method: str) -> tuple[int, str] | None:
            if self.headers.get("Origin") is not None:
                return 403, "browser origins are not allowed"
            if loopback and not is_loopback(_host_name(self.headers.get("Host", ""))):
                return 403, "unexpected Host header"
            if token:
                given = self.headers.get("Authorization", "").encode("utf-8", "replace")
                if not hmac.compare_digest(given, expected):
                    return 401, "missing or wrong bearer token"
            if method == "POST":
                kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if kind != "application/json":
                    return 415, "Content-Type must be application/json"
            return None

        def _body(self) -> dict[str, Any] | tuple[int, str]:
            if self.headers.get("Transfer-Encoding"):
                return 411, "send a Content-Length, not a transfer encoding"
            text = self.headers.get("Content-Length", "0").strip() or "0"
            if not text.isdigit():
                return 400, "invalid Content-Length"
            length = int(text)
            if length > MAX_BODY:
                return 413, "body too large"
            raw = self.rfile.read(length) if length else b""
            if len(raw) != length:
                return 400, "incomplete body"
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, RecursionError):
                return 400, "body is not JSON"
            if not isinstance(body, dict):
                return 400, "body must be a JSON object"
            return body

        def _dispatch(self, method: str) -> None:
            try:
                refused = self._refusal(method)
                if refused is not None:
                    self._reply(refused[0], {"error": refused[1]})
                    return
                body: dict[str, Any] = {}
                if method == "POST":
                    parsed = self._body()
                    if isinstance(parsed, tuple):
                        self._reply(parsed[0], {"error": parsed[1]})
                        return
                    body = parsed
                status, payload = service.handle(method, self.path.split("?")[0], body)
                self._reply(status, payload)
            except (TimeoutError, ConnectionError):
                self.close_connection = True
            except Exception:  # noqa: BLE001 - never leak details to the client
                traceback.print_exc(file=sys.stderr)
                try:
                    self._reply(500, {"error": "internal error"})
                except OSError:
                    self.close_connection = True

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _BoundedServer((host, port), Handler, max_connections)
