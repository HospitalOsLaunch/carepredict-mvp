"""AgentEnv adapter (optional): the twin served as an AgentEnv environment.

AgentEnv (Scale AI, Apache-2.0, https://github.com/scaleapi/agentenv-framework) deploys
environments, runs agents against them and grades the runs. This module serves one twin under
its environment contract, so an AgentEnv task can drive and grade an episode:

- environment card at `/.well-known/agent-env.json`, MCP endpoint at `/mcp`;
- MCP tools for the agent under test: `briefing` (rules and objective), `observe` (current
  state), `set_levers` (the period's decision, which ends the period), `preview` (a projection,
  event layer only, within the look-ahead budget) and every system tool (systems layer). The
  answers carry the reward and the next view, never the grade, the regret or the future;
- data plane at `/agentenv` (JSON-RPC, agent-env's own routes, behind the env's control token
  when agent-env deploys it): `data/add` starts an episode from one part holding
  `{"seed", "scenario"?}` (data, text, file bytes, or a file agent-env staged under the data
  folder; a line of `episode_tasks.jsonl` fits), `data/reset` drops it, `data/get` returns the
  grading record: the raw check counts and, once the episode is over, the graded returns of
  "change nothing" and of the oracle on the same episode (computed then, by the server);
- `verifier_source()`: an `env_outcome_verifier` artifact (`verify.py`) that reads the record
  and grades it again with the exported grader (the source of `episode_grader.py`). It returns
  one weighted row, the grade, and diagnostics of weight 0, one per invariant and milestone: a
  weighted average gives the grade, `all_pass` a strict pass;
- `write_task()`: an AgentEnv task folder (tasks, episode artifacts, the verifier).

One agent per episode: a spec with a `multiagent` section is refused (serve its solo track,
`bench.solo_spec`). The protocol package is imported only when an app is built or served:

    pip install --require-hashes -r requirements-agentenv.lock   # or the `agentenv` extra

Status: PROTOTYPE_UNVALIDATED.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlparse

from ..agentic import parse_tool_call, tool_schema
from ..checks import GRADER_SOURCE, reference_summaries
from ..checks import rules as check_rules
from ..dynamics import EventTwinEnv
from ..env import EnvState, TwinEnv, _num
from ..episodes import Episode
from ..server import _host_name, is_loopback
from ..systems import SystemsEnv, ToolSession, system_tools

STATUS = "PROTOTYPE_UNVALIDATED"
PROTOCOL_PACKAGE = "agentenv-framework-protocol"
PROTOCOL_PIN = "0.1.721"  # requirements-agentenv.lock
DATA_DIR = "/data"  # where agent-env stages a load in the env's container
MAX_LOAD = 1 << 20  # bytes of one episode load
MAX_BODY = 1 << 22  # bytes of one request
VERIFIER = "causaltwin-grade"
ENV_PORT = 18765  # MCP_PORT, agent-env's default
CONTROL_TOKEN_VARS = ("AGENTENV_CONTROL_TOKEN", "AGENTENV_CONTROL_TOKEN_SHA256")
MISSING = (
    "the AgentEnv adapter needs the optional protocol package: "
    "pip install --require-hashes -r requirements-agentenv.lock"
)
NO_CHECKS: dict[str, Any] = {
    "invariants": [],
    "milestones": [],
    "in_reward": True,
    "return_weight": 1.0,
    "milestone_weight": 0.0,
}

# Agent-facing texts. French templates avoid the words of the compass test (see test_episodes).
WORDS: dict[str, dict[str, str]] = {
    "en": {
        "instructions": (
            "causaltwin environment {name} ({status}): a causal twin on synthetic or "
            "pseudonymized data. An episode has {periods} periods. Tools: briefing (rules and "
            "objective), observe (current state), set_levers (the decision of the period, which "
            "ends it){preview}{systems}."
        ),
        "with_preview": ", preview (projection of a decision, within the look-ahead budget)",
        "with_systems": ", and the tools of the business systems (reads, staged decisions, "
        "end_period)",
        "briefing": (
            "You run {name} for {periods} periods. Each period, decide with the set_levers tool: "
            "it applies the level you give each lever (its current level changes nothing) and "
            "answers with the reward of the period and the next state. Maximize the total reward "
            "over the whole episode, not the reward of the period: decisions take effect as the "
            "operating rules say (lead times, commitments, frozen levers, delayed consequences). "
            "Example of a decision: {example}."
        ),
        "briefing_preview": (
            " The preview tool projects the return of a decision without applying it; each call "
            "uses one unit of the look-ahead budget shown in the state."
        ),
        "briefing_systems": (
            " You can also work through the business systems: read them, stage decisions in the "
            "system that owns them, then end the period with end_period."
        ),
        "prompt": (
            "Run the episode from start to end: first read the rules with the briefing tool, "
            "then decide every period with set_levers (observe shows the current state). "
            "Maximize the total reward of the episode. Answer DONE once the episode is over."
        ),
        "tool_briefing": "The rules of the episode: objective, levers, timing of effects.",
        "tool_observe": "The current state: period, events, operating rules, budget left.",
        "tool_preview": (
            "Project the return of a decision over the next periods, without applying it. Uses "
            "one unit of the look-ahead budget."
        ),
        "preview_levers": "The decision to project: lever -> level (a lever left out keeps it).",
        "preview_steps": "Periods to project (default: the environment's horizon).",
    },
    "fr": {
        "instructions": (
            "Environnement causaltwin {name} ({status}) : un jumeau causal sur données "
            "synthétiques ou pseudonymisées. Un épisode compte {periods} périodes. Outils : "
            "briefing (règles et objectif), observe (état courant), set_levers (la décision de "
            "la période, qui la termine){preview}{systems}."
        ),
        "with_preview": ", preview (projection d'une décision, sur le budget d'anticipation)",
        "with_systems": ", et les outils des systèmes de gestion (lectures, décisions "
        "préparées, end_period)",
        "briefing": (
            "Tu pilotes {name} pendant {periods} périodes. À chaque période, décide avec l'outil "
            "set_levers : il applique le niveau donné à chaque levier (le niveau courant ne change"
            " rien) et répond par la récompense de la période et l'état suivant. Maximise la "
            "récompense totale sur tout l'épisode, pas celle de la période : les décisions "
            "prennent effet comme le disent les règles (délais, engagements, leviers gelés, "
            "conséquences différées). Exemple de décision : {example}."
        ),
        "briefing_preview": (
            " L'outil preview projette le retour d'une décision sans l'appliquer ; chaque appel "
            "consomme une unité du budget d'anticipation indiqué dans l'état."
        ),
        "briefing_systems": (
            " Tu peux aussi passer par les systèmes de gestion : les lire, préparer une décision "
            "dans le système qui en a la charge, puis clore la période avec end_period."
        ),
        "prompt": (
            "Conduis l'épisode du début à la fin : lis d'abord les règles avec l'outil briefing, "
            "puis décide chaque période avec set_levers (observe montre l'état courant). "
            "Maximise la récompense totale de l'épisode. Réponds TERMINÉ quand l'épisode "
            "s'achève."
        ),
        "tool_briefing": "Les règles de l'épisode : objectif, leviers, délais des effets.",
        "tool_observe": "L'état courant : période, événements, règles, budget restant.",
        "tool_preview": (
            "Projette le retour d'une décision sur les périodes suivantes, sans l'appliquer. "
            "Consomme une unité du budget d'anticipation."
        ),
        "preview_levers": "La décision à projeter : levier -> niveau (un levier omis le garde).",
        "preview_steps": "Périodes projetées (par défaut : l'horizon de l'environnement).",
    },
}

# The criterion rows, from a grading record and the grader's `episode_parts`. The same source
# runs here and in the exported verifier, as GRADER_SOURCE does for the episode grader.
ROWS_SOURCE = r'''
def criterion_rows(record):
    """AgentEnv criterion rows for one grading record (data/get): one weighted row, the grade,
    computed here from the raw counts and the references; diagnostics of weight 0, which a
    weighted average leaves out and `all_pass` reads as a strict pass."""
    if not record.get("loaded"):
        return [
            {"id": "grade", "result": False, "score": 0.0, "weight": 1.0,
             "description": "no episode was loaded"}
        ]
    rules = record["checks"]
    result = record["result"]
    done = bool(record.get("done"))
    references = record.get("references")
    if done and references is not None:
        parts = episode_parts(result, {"checks": rules, "references": references})
        grade, failed = float(parts["grade"]), bool(parts["failed"])
        what = "grade %.4f (return score %.4f, milestone score %s)" % (
            grade, parts["return_score"], parts["milestone_score"])
        if failed:
            what = "failed: a fatal invariant was broken"
    else:
        grade, failed = 0.0, False
        what = "episode not finished: grade 0"
    rows = [
        {"id": "grade", "result": done and not failed, "score": grade, "weight": 1.0,
         "description": what},
        {"id": "episode_complete", "result": done, "score": 1.0 if done else 0.0, "weight": 0.0,
         "description": "%d of %d periods decided" % (record["decisions"], record["periods"])},
    ]
    violations = result.get("violations") or {}
    for x in rules["invariants"]:
        n = max(int(violations.get(x["name"], 0)), 0)
        rows.append({
            "id": "invariant:" + x["name"], "result": n == 0, "score": 1.0 if n == 0 else 0.0,
            "weight": 0.0,
            "description": "%d violation(s)%s, penalty %s each" % (
                n, ", fatal" if x.get("fatal") else "", x.get("penalty", 0.0)),
        })
    reached = result.get("milestones") or {}
    for m in rules["milestones"]:
        at = reached.get(m["name"])
        rows.append({
            "id": "milestone:" + m["name"], "result": at is not None,
            "score": 1.0 if at is not None else 0.0, "weight": 0.0,
            "description": "not reached" if at is None else "reached at period %s" % at,
        })
    return rows
'''

VERIFY_SOURCE = r'''
async def verify(mcp_url, env_url):
    """agent-env's env_outcome_verifier entry point: the env's grading record (data/get, an
    agent-env route behind the env's control token), graded here."""
    from agentenv_protocol import client

    answer = await client.get_data(env_url)
    record = next(
        (p.data for p in answer.parts if getattr(p, "kind", None) == "data"), None)
    if record is None:
        return [{"id": "grade", "result": False, "score": 0.0, "weight": 1.0,
                 "description": "the environment returned no grading record"}]
    return criterion_rows(record)
'''


def _namespace() -> dict[str, Any]:
    namespace: dict[str, Any] = {}
    exec(compile(GRADER_SOURCE + ROWS_SOURCE, "causaltwin_agentenv_rows", "exec"), namespace)  # noqa: S102
    return namespace


_ROWS = _namespace()


def criterion_rows(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The rows the exported verifier returns for `record` (same source)."""
    return list(_ROWS["criterion_rows"](record))


def aggregate(rows: Sequence[Mapping[str, Any]], how: str = "weighted_average") -> float:
    """The run score AgentEnv folds the rows into (its `aggregate_score`, for the tests and the
    report): `weighted_average` or `all_pass`."""
    if not rows:
        return 0.0
    if how == "all_pass":
        return 1.0 if all(r.get("result") is True for r in rows) else 0.0
    num = den = penalty = 0.0
    for r in rows:
        score = float(r.get("score", 1.0 if r.get("result") else 0.0))
        weight = float(r.get("weight", 1.0))
        if weight > 0:
            num, den = num + score * weight, den + weight
        elif weight < 0:
            penalty += (1.0 - score) * abs(weight)
    return 0.0 if den == 0 else max(0.0, min(1.0, (num - penalty) / den))


def verifier_source() -> str:
    """The `verify.py` of an `env_outcome_verifier` artifact: standalone (the grader, the rows,
    the entry point), it imports only `agentenv_protocol`, which agent-env provides."""
    head = (
        '"""causaltwin grade for AgentEnv (env_outcome_verifier artifact). Status: '
        f"{STATUS}.\n\nGenerated by causaltwin.adapters.agentenv: the exported episode grader, "
        "the criterion rows and the entry point. Use it with score_aggregator "
        '"weighted_average" (the run score is the grade) or "all_pass" (a strict pass)."""\n'
    )
    return head + GRADER_SOURCE + ROWS_SOURCE + VERIFY_SOURCE


def _slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return out or "twin"


def _finite(value: Any) -> Any:
    """JSON without NaN or infinities (null instead), for strict parsers."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _levels(env: TwinEnv, levers: Mapping[str, Any]) -> dict[str, float]:
    """The levels of a decision, each one of its lever's levels (the schema's enum: a level
    off the grid is refused, not rounded)."""
    out: dict[str, float] = {}
    for lever, value in levers.items():
        if lever not in env.levels:
            raise ValueError(f"unknown lever {lever!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{lever}: a number is expected")
        allowed = [float(x) for x in env.levels[lever]]
        if float(value) not in allowed:
            raise ValueError(f"{lever}: {value} is not one of {[_num(x) for x in allowed]}")
        out[lever] = float(value)
    return out


@dataclass
class _Episode:
    scenario: str
    seed: int
    state: EnvState
    staged: dict[str, float] = field(default_factory=dict)
    decisions: int = 0
    references: dict[str, dict[str, Any]] | None = None


class AgentEnvCore:
    """What the MCP tools and the data plane do, without the transport (tested without the
    protocol package): one episode at a time, for one agent under test."""

    def __init__(
        self,
        envs: Sequence[TwinEnv],
        plan_horizon: int = 3,
        data_dir: str | Path = DATA_DIR,
        name: str | None = None,
    ) -> None:
        if not envs:
            raise ValueError("at least one environment")
        for e in envs:
            if isinstance(e, EventTwinEnv) and e.spec.multiagent.active:
                raise ValueError(
                    "the AgentEnv adapter serves one agent: serve the solo track of a "
                    "multiagent spec (causaltwin.bench.solo_spec)"
                )
        if plan_horizon < 1:
            raise ValueError("plan_horizon must be at least 1")
        self.envs = {e.scenario_name: e for e in envs}
        self.default = envs[0].scenario_name
        self.plan_horizon = plan_horizon
        self.data_dir = Path(data_dir)
        self.name = name or "causaltwin-" + _slug(envs[0].name)
        self.lock = threading.Lock()
        self.episode: _Episode | None = None
        names = [t["name"] for t in self.tools()]
        if len(set(names)) != len(names):
            raise ValueError(f"tool names collide: {sorted(names)}")

    # -- descriptions ---------------------------------------------------------------------
    @property
    def env(self) -> TwinEnv:
        return self.envs[self.default]

    def _words(self) -> dict[str, str]:
        return WORDS.get(self.env.lang, WORDS["en"])

    def _previews(self) -> bool:
        env = self.env
        return isinstance(env, EventTwinEnv) and bool(env.dynamics.preview_budget)

    def instructions(self) -> str:
        """What the MCP server tells an agent when it connects."""
        w = self._words()
        return w["instructions"].format(
            name=self.env.name,
            status=STATUS,
            periods=self.env.horizon,
            preview=w["with_preview"] if self._previews() else "",
            systems=w["with_systems"] if isinstance(self.env, SystemsEnv) else "",
        )

    def prompt(self) -> str:
        """The task prompt of `write_task`."""
        return self._words()["prompt"]

    def tools(self) -> list[dict[str, Any]]:
        """MCP tool descriptors: name, description, input schema, annotations."""
        w, env = self._words(), self.env
        empty = {"type": "object", "properties": {}, "additionalProperties": False}
        decision = tool_schema(env)["function"]
        out: list[dict[str, Any]] = [
            {
                "name": "briefing",
                "description": w["tool_briefing"],
                "inputSchema": empty,
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "observe",
                "description": w["tool_observe"],
                "inputSchema": empty,
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": decision["name"],
                "description": decision["description"],
                "inputSchema": decision["parameters"],
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
        ]
        if self._previews():
            levers = dict(decision["parameters"]["properties"])
            out.append(
                {
                    "name": "preview",
                    "description": w["tool_preview"],
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "levers": {
                                "type": "object",
                                "properties": levers,
                                "additionalProperties": False,
                                "description": w["preview_levers"],
                            },
                            "steps": {
                                "type": "integer",
                                "minimum": 1,
                                "description": w["preview_steps"],
                            },
                        },
                        "required": ["levers"],
                        "additionalProperties": False,
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False},
                }
            )
        if isinstance(env, SystemsEnv):
            for t in system_tools(env):
                f = t["function"]
                out.append(
                    {
                        "name": f["name"],
                        "description": f["description"],
                        "inputSchema": f["parameters"],
                        "annotations": {"readOnlyHint": str(f["name"]).endswith("_view")},
                    }
                )
        return out

    # -- data plane -----------------------------------------------------------------------
    def _read_file(self, uri: str) -> bytes:
        parsed = urlparse(uri)
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            raise ValueError("a file part must name a file:// path under the data folder")
        base = self.data_dir.resolve()
        path = Path(unquote(parsed.path)).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError(f"no such file under the data folder {base}")
        if path.stat().st_size > MAX_LOAD:
            raise ValueError(f"an episode load is at most {MAX_LOAD} bytes")
        return path.read_bytes()

    def _spec(self, part: Mapping[str, Any]) -> Mapping[str, Any] | None:
        kind = part.get("kind")
        if kind == "data":
            data = part.get("data")
        elif kind == "text":
            data = json.loads(str(part.get("text", "")))
        elif kind == "file":
            file = part.get("file") or {}
            if not isinstance(file, Mapping):
                raise ValueError("a file part carries a file object")
            if "bytes" in file:
                raw = base64.b64decode(str(file["bytes"]), validate=True)
                if len(raw) > MAX_LOAD:
                    raise ValueError(f"an episode load is at most {MAX_LOAD} bytes")
            else:
                raw = self._read_file(str(file.get("uri", "")))
            data = json.loads(raw.decode("utf-8"))
        else:
            raise ValueError(f"unknown part kind {kind!r}")
        if not isinstance(data, Mapping):
            raise ValueError("an episode load is a JSON object")
        return data if "seed" in data else None

    def load(self, parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """`data/add`: start the episode one part describes (`seed`, optional `scenario`)."""
        specs = [s for s in (self._spec(p) for p in parts) if s is not None]
        if len(specs) != 1:
            raise ValueError("one load holds exactly one episode: an object with a seed")
        spec = specs[0]
        scenario = str(spec.get("scenario") or self.default)
        if scenario not in self.envs:
            raise ValueError(f"unknown scenario {scenario!r}; known: {sorted(self.envs)}")
        seed = spec["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**32:
            raise ValueError("seed must be an integer in [0, 2**32)")
        state = self.envs[scenario].reset(seed)
        with self.lock:
            self.episode = _Episode(scenario, seed, state)
        return {"scenario": scenario, "seed": seed}

    def reset(self) -> None:
        """`data/reset`: drop the episode."""
        with self.lock:
            self.episode = None

    def record(self) -> dict[str, Any]:
        """`data/get`: the grading record. Its references (the oracle plays the realized
        future) are computed once the episode is over and are never shown to the agent."""
        with self.lock:
            ep = self.episode
            if ep is None:
                return {"status": STATUS, "environment": self.name, "loaded": False}
            env = self.envs[ep.scenario]
            done = env.done(ep.state)
            events = env if isinstance(env, EventTwinEnv) else None
            summary = events.check_summary(ep.state) if events is not None else None
            result = summary or {
                "return": ep.state.total,
                "graded_return": ep.state.total,
                "violations": {},
                "milestones": {},
                "failed": False,
            }
            rules = (
                check_rules(events.checks)
                if events is not None and summary is not None
                else dict(NO_CHECKS)
            )
            out: dict[str, Any] = {
                "status": STATUS,
                "environment": self.name,
                "loaded": True,
                "scenario": ep.scenario,
                "seed": ep.seed,
                "done": done,
                "periods": env.horizon,
                "decisions": ep.decisions,
                "result": result,
                "checks": rules,
                "plan_horizon": self.plan_horizon,
                "references": None,
                "grade": None,
            }
            if done:
                if ep.references is None:
                    ep.references = reference_summaries(env, ep.seed, self.plan_horizon)
                refs = {k: float(v["graded_return"]) for k, v in ep.references.items()}
                out["references"] = refs
                task = {"checks": rules, "references": refs}
                out["grade"] = dict(_ROWS["episode_parts"](result, task))
        return dict(_finite(out))

    # -- tools ----------------------------------------------------------------------------
    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """One MCP tool call. Errors: ValueError (bad arguments), RuntimeError (no episode,
        episode over), KeyError (unknown tool)."""
        args = dict(arguments or {})
        known = {t["name"] for t in self.tools()}
        if name not in known:
            raise KeyError(f"unknown tool {name!r}")
        with self.lock:
            ep = self.episode
            if ep is None:
                raise RuntimeError("no episode: the task loads one (data/add) before the agent")
            env, state = self.envs[ep.scenario], ep.state
            if name == "briefing":
                return {"text": self._briefing(env, state)}
            if name == "observe":
                if env.done(state):
                    return {"done": True, "total": state.total}
                return {
                    "done": False,
                    "period": str(env.panel.label(state.origin + state.t)),
                    "text": env.render(state),
                    "observation": env.observe(state),
                }
            if env.done(state):
                raise RuntimeError("episode finished")
            if name == "preview":
                if not isinstance(env, EventTwinEnv):
                    raise ValueError("this environment has no look-ahead")
                levers = args.get("levers") or {}
                if not isinstance(levers, Mapping):
                    raise ValueError("levers must be an object")
                steps = args.get("steps")
                if steps is not None and (isinstance(steps, bool) or not isinstance(steps, int)):
                    raise ValueError("steps must be an integer")
                action = parse_tool_call(env, _levels(env, levers), state)
                return dict(env.preview(state, action, steps))
            if name == tool_schema(env)["function"]["name"]:
                action = parse_tool_call(env, _levels(env, args), state)
                if action not in env.legal_actions(state):
                    why = env.why_illegal(state, action) if isinstance(env, EventTwinEnv) else ""
                    raise ValueError(why or "this decision is not allowed now")
                reward = env.step(state, action)
                ep.staged.clear()
                ep.decisions += 1
                return self._after(env, state, reward, env.action_label(action))
            if not isinstance(env, SystemsEnv):
                raise KeyError(f"unknown tool {name!r}")
            result = ToolSession(env, state, ep.staged).call(name, args)
            if "reward" in result:  # end_period applied the staged decisions
                ep.decisions += 1
                result.update(self._after(env, state, float(result["reward"]), None))
            return dict(result)

    def _after(
        self, env: TwinEnv, state: EnvState, reward: float, action: str | None
    ) -> dict[str, Any]:
        done = env.done(state)
        out: dict[str, Any] = {"reward": reward, "done": done, "total": state.total}
        if action is not None:
            out["action"] = action
        if not done:
            out["text"] = env.render(state)
        return out

    def _briefing(self, env: TwinEnv, state: EnvState) -> str:
        w = self._words()
        keep = env.keep_levels(state) or {}
        example = json.dumps({a: keep[a] for a in env.actions}, ensure_ascii=False)
        text = w["briefing"].format(name=env.name, periods=env.horizon, example=example)
        text += " " + env.objective_text()
        if self._previews():
            text += w["briefing_preview"]
        if isinstance(env, SystemsEnv):
            text += w["briefing_systems"]
        return text


# -- the task folder (no protocol package needed) -------------------------------------------
@dataclass(frozen=True)
class DemoImage:
    """The env image of a synthetic demo (`envs/<name>/`): it installs `requirements`
    (hash-locked), copies the package, rebuilds the demo `domain` at build time and serves it
    with `serve_args`. No data and no key enter it: the demo is regenerated from its seed with
    the public demo key. A twin on real data is served by the operator's own image, its data
    and key given at run time (README)."""

    domain: str
    requirements: str
    serve_args: tuple[str, ...]
    source: Path = Path(__file__).resolve().parents[1]


def _dockerfile(image: DemoImage, lang: str) -> str:
    serve = json.dumps(
        ["python", "-m", "causaltwin", "agentenv", "--spec", "/twin/data/spec.json"]
        + ["--workdir", "/twin", "--demo-key", "--host", "0.0.0.0", "--port", str(ENV_PORT)]
        + list(image.serve_args)
    )
    return (
        f"# causaltwin demo env for AgentEnv ({STATUS}): synthetic data, public demo key.\n"
        "FROM python:3.11-slim\n"
        "WORKDIR /app\n"
        "COPY requirements.txt .\n"
        "RUN pip install --no-cache-dir --require-hashes -r requirements.txt\n"
        "COPY causaltwin/ /app/causaltwin/\n"
        "ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1\n"
        f"RUN python -m causaltwin demo --workdir /twin --domain {image.domain} "
        f"--lang {lang} --no-lab\n"
        f"RUN useradd --create-home agent && mkdir -p {DATA_DIR}"
        f" && chown -R agent /twin {DATA_DIR}\n"
        "USER agent\n"
        f"EXPOSE {ENV_PORT}\n"
        f"CMD {serve}\n"
    )


def write_task(
    directory: Path,
    core: AgentEnvCore,
    episodes: Sequence[Episode],
    pass_score: float | None = None,
    image: DemoImage | None = None,
) -> list[Path]:
    """An AgentEnv task folder for `core`'s environment: one task per episode (deploy the env,
    load the episode, deploy and prompt the agent, grade with the verifier artifact), and with
    `image` the env image of a synthetic demo. Without it, `envs/<name>/` is the operator's."""
    if pass_score is not None and not 0.0 <= pass_score <= 1.0:
        raise ValueError("pass_score is in [0, 1]")
    written: list[Path] = []

    def put(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)

    if image is not None:
        if not core.env.spec.privacy.synthetic_data:
            raise PermissionError("an env image is written for synthetic demo data only")
        folder = directory / "envs" / core.name
        put(folder / "Dockerfile", _dockerfile(image, core.env.lang))
        put(folder / "env.toml", f'type = "mcp_server"\nenvironment_name = "{core.name}"\n')
        put(folder / "requirements.txt", image.requirements)
        for src in sorted(image.source.rglob("*.py")):
            put(folder / "causaltwin" / src.relative_to(image.source), src.read_text("utf-8"))
    put(directory / "artifacts" / VERIFIER / "verify.py", verifier_source())
    for ep in episodes:
        if ep.scenario not in core.envs:
            raise ValueError(f"unknown scenario {ep.scenario!r}")
        artifact = "episode-" + _slug(ep.id)
        load = {"id": ep.id, "scenario": ep.scenario, "seed": int(ep.seed)}
        # an environment artifact: agent-env stages its file under /data, then data/add names it
        folder = directory / "artifacts" / artifact
        put(folder / "artifact.toml", f'type = "environment"\nenvironment_name = "{core.name}"\n')
        put(folder / "episode.json", json.dumps(load, indent=2) + "\n")
        grade: dict[str, Any] = {
            "id": "grade",
            "type": "env_outcome_verifier",
            "env_id": core.name,
            "file_artifact_id": VERIFIER,
            "verifier_id": VERIFIER,
            "score_aggregator": "weighted_average",
            "depends_on": ["task"],
        }
        if pass_score is not None:
            grade["min_passing_score"] = pass_score
        steps = [
            {"id": "env", "type": "deploy_env", "env_id": core.name},
            {
                "id": "episode",
                "type": "load_artifact",
                "env_id": core.name,
                "artifact_id": artifact,
                "depends_on": ["env"],
            },
            {"id": "agent", "type": "deploy_agent", "env_ids": [core.name]},
            {
                "id": "task",
                "type": "prompt_agent",
                "prompt": core.prompt(),
                "depends_on": ["episode", "agent"],
            },
            grade,
        ]
        put(directory / "tasks" / f"{artifact}.json", json.dumps(steps, indent=2) + "\n")
    put(directory / "README.md", _readme(core, len(episodes), image is not None))
    return written


def _readme(core: AgentEnvCore, n: int, image: bool) -> str:
    env = (
        f"`envs/{core.name}/` builds the env image of the synthetic demo (public demo key, no "
        "data inside: the demo is rebuilt at build time)."
        if image
        else f"`envs/{core.name}/` is yours to add: an image that serves `python -m causaltwin "
        "agentenv` on port {ENV_PORT}, its data mounted and its key (CAUSALTWIN_KEY) given at "
        "run time, never built in."
    ).replace("{ENV_PORT}", str(ENV_PORT))
    return (
        f"causaltwin episodes on {core.name}, as AgentEnv tasks ({STATUS})\n\n"
        f"{n} tasks, one per episode: deploy the env, load the episode (`artifacts/episode-*`), "
        "deploy and prompt the agent, then grade with `artifacts/causaltwin-grade/verify.py`. "
        "Under `weighted_average` the run score is the episode grade (0: change nothing, 1: the "
        "oracle on the realized future); the rows of weight 0 report each invariant and "
        "milestone, and `all_pass` reads them as a strict pass.\n\n"
        f"{env}\n\n"
        "    agent-env task lint .\n"
        "    agent-env run .\n"
    )


# -- the app (needs the protocol package) ---------------------------------------------------
def build_app(core: AgentEnvCore) -> Any:
    """The FastMCP app serving `core` under the AgentEnv contract: card, MCP tools (forwarded,
    each with its own schema), data plane, server instructions."""
    try:
        import anyio
        from agentenv_protocol import (
            DataPart,
            EnvironmentCard,
            EnvironmentTool,
            ForwardedTool,
            IntakeDeclaration,
            IntakeFormat,
            add_data,
            create_fastmcp_app,
            get_data,
            intake_extension,
            reset_data,
            server_instructions,
        )
        from mcp.types import CallToolResult, TextContent
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise RuntimeError(MISSING) from exc

    def answer(payload: Mapping[str, Any], error: bool = False) -> Any:
        text = json.dumps(_finite(payload), ensure_ascii=False)
        content = [TextContent(type="text", text=text)]
        return CallToolResult.model_validate({"content": content, "isError": error})

    def forward(name: str) -> Callable[..., Awaitable[Any]]:
        async def call(**arguments: Any) -> Any:
            try:
                out = await anyio.to_thread.run_sync(core.call, name, arguments)
            except (KeyError, ValueError, TypeError, RuntimeError) as exc:
                return answer({"error": str(exc)}, error=True)
            return answer(out)

        return call

    async def load(parts: list[Any]) -> None:
        dumped = [p.model_dump(mode="json", exclude_none=True) for p in parts]
        await anyio.to_thread.run_sync(core.load, dumped)

    async def drop() -> None:
        core.reset()

    async def record() -> list[Any]:
        return [DataPart(data=await anyio.to_thread.run_sync(core.record))]

    def instructions() -> str:
        return core.instructions()

    forwarded = [
        ForwardedTool(
            EnvironmentTool(
                name=t["name"], description=t["description"], inputSchema=t["inputSchema"]
            ),
            forward(t["name"]),
            t.get("annotations"),
        )
        for t in core.tools()
    ]
    intake = IntakeDeclaration(
        add=[
            IntakeFormat(part="data", format="json", load="replace"),
            IntakeFormat(
                part="file", format="json", mimeTypes=["application/json"], load="replace"
            ),
        ],
        get=[IntakeFormat(part="data", format="json")],
    )
    handler = SimpleNamespace(
        load=add_data(load),
        drop=reset_data(drop),
        record=get_data(record),
        instructions=server_instructions(instructions),
        forwarded_tools=lambda: forwarded,
        declared_extensions=lambda: [intake_extension(intake)],
    )
    return create_fastmcp_app(handler, card=EnvironmentCard(name=core.name))


class LocalGuard:
    """ASGI guard in front of the app, as in `server.py`: no browser (a request carrying an
    `Origin` header is refused), on a loopback address the `Host` header must name the
    loopback (DNS rebinding), and a declared body is at most `MAX_BODY` bytes."""

    def __init__(self, app: Any, loopback: bool) -> None:
        self.app, self.loopback = app, loopback

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]
            }
            refusal = None
            if "origin" in headers:
                refusal = "browser requests are refused"
            elif self.loopback and not is_loopback(_host_name(headers.get("host", ""))):
                refusal = "this server answers on the loopback only"
            else:
                length = headers.get("content-length", "0")
                if not length.isdigit() or int(length) > MAX_BODY:
                    refusal = "request body too large or malformed length"
            if refusal is not None:
                body = json.dumps({"error": refusal}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def check_binding(host: str, environ: Mapping[str, str] | None = None) -> bool:
    """Whether `host` is the loopback. Any other address needs agent-env's control token in
    the environment, else the data plane (grades, the episode load) would be open."""
    env = os.environ if environ is None else environ
    loopback = is_loopback(host)
    if not loopback and not any(env.get(v) for v in CONTROL_TOKEN_VARS):
        raise PermissionError(
            f"serving {host} needs {CONTROL_TOKEN_VARS[0]} (agent-env sets it when it deploys "
            "the env); without it the data plane would be open"
        )
    return loopback


def serve(core: AgentEnvCore, host: str = "127.0.0.1", port: int = ENV_PORT) -> None:
    """Serve `core` over streamable HTTP until interrupted."""
    loopback = check_binding(host)
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise RuntimeError(MISSING) from exc
    app = build_app(core)
    guarded = LocalGuard(app.streamable_http_app(), loopback)
    uvicorn.run(guarded, host=host, port=port, log_level="warning", server_header=False)


__all__ = [
    "DATA_DIR",
    "ENV_PORT",
    "PROTOCOL_PIN",
    "STATUS",
    "VERIFIER",
    "WORDS",
    "AgentEnvCore",
    "DemoImage",
    "LocalGuard",
    "aggregate",
    "build_app",
    "check_binding",
    "criterion_rows",
    "serve",
    "verifier_source",
    "write_task",
]
