"""Several agents on one twin: own levers, own governance roles, own objectives, partial
observations, arbitration of conflicts on shared levers and messages (pillar 3).

Each period:

1. every agent sees its own view: the state restricted to what it observes (variables,
   systems, and the event messages about them), the levels its levers may take now, the
   messages addressed to it and the arbitrations of the previous period;
2. every agent answers with levels for its own levers (a lever left out keeps its decision)
   and at most `max_messages` messages;
3. the decisions are combined: a lever keeps its decision unless an agent deciding it changes
   it; when several agents change a shared lever differently, the agent listed first in the
   spec wins and the others are told at the next period. A lever no agent decides keeps its
   decision;
4. the twin steps once with the combined action (event layer, governance, systems, as for a
   single agent); every agent receives its own reward; messages reach their recipients at the
   next period.

Rewards. The team reward is the environment's reward. An agent's reward is `team` x the team
reward + its objective terms on the realized variables + weights on the ledger lines of the
period (systems) - the costs of its own levers (`lever_costs`). With team weight 0 and
partial objectives (the sales of a commercial agent, the stock costs of a purchasing agent),
conflicts of interest become measurable.

Grading, on the realized future (never shown to the agents):

- team regret: the best counterfactual team return over `regret_horizon` periods among the
  joint actions the agents can take, minus the return of the combined action;
- agent regret: the agent's best return among its own options, the other agents' decisions
  held fixed (a unilateral deviation, arbitration included), minus the return of its
  decision. Both follow the counterfactual window with "change nothing", as in
  `episodes.py`.

Reference joint policies, on the same seeds (paired):

- `keep`, `behaviour` (the observed behaviour, split by ownership, within each role),
  `random` (each agent draws among its options);
- `forecast_self`: each agent plays its best response to the others keeping their
  decisions, on forecast branches: decentralized, without communication;
- `forecast_team`: a central planner on forecast branches (team reward), its plan split by
  ownership;
- `oracle`: the team's best counterfactual return on the realized future (privileged).

`forecast_team - forecast_self` measures the price of decentralization (a price of anarchy)
on the twin: what selfish, uncoordinated agents lose against a planner with the same
information.

Model agents are stateless, as in `episodes.py`: one call per agent and period carrying its
view, its recent history and, within the period, the reason a previous answer was refused.
The look-ahead budget of the event layer is not offered to agents in this mode.
"""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np

from .checks import render_checks
from .dynamics import EventState, EventTwinEnv, _ev, branch_rng, redraw_future
from .env import _fmt, _num, finite
from .episodes import (
    HISTORY,
    Episode,
    _normalized,
    _summary,
    check_report,
    last_json_object,
    load_episodes,
)
from .evaluate import Backend, Completion
from .spec import AgentSpec, Checks
from .systems import SystemsState

STATUS = "PROTOTYPE_UNVALIDATED"
REFERENCES = ("keep", "behaviour", "random", "forecast_self", "forecast_team", "oracle")
BROADCAST = "all"
MAX_JOINT = 4096  # joint actions graded per period

WORDS = {
    "en": {
        "system": (
            "You are {agent}, one of {n} agents running {name} together for {periods} "
            "periods. {role}You decide only: {levers}. The other agents: {others}. When "
            "several agents change a shared lever differently, the first in this order wins: "
            "{order}. You see only part of the state; the others see other parts. Your reward "
            "per period: {objective} Maximize your total reward over the whole episode, not the "
            "reward of the period: decisions take effect as the operating rules say (lead "
            "times, approvals, frozen levers, delayed consequences). {messages}End your answer "
            "with one JSON object on its own line: the level of your levers{optional}, for "
            "example {example}. A lever you leave out keeps its current level."
        ),
        "role": "Your role: {text}. ",
        "messages": (
            "You may send at most {m} short messages per period ({c} characters at most), "
            'delivered at the next period: "to" is an agent or "all". '
        ),
        "optional": ' and, optionally, your "messages"',
        "example_text": "promotion planned next period",
        "common": "the common reward ({text})",
        "lever_costs": "minus the costs of your levers",
        "options": "Your levers (levels allowed now)",
        "current": "current",
        "frozen": "frozen",
        "shared": "also decided by {agents}",
        "inbox": "Messages received",
        "from": "from {agent}",
        "notices": "Arbitration of the last period",
        "overridden": "{lever}: you asked {value}, {winner} decided {applied} (it comes first)",
        "objective": "Your reward per period:",
        "history": "Your recent periods",
        "reward": "your reward",
        "progress": "Period {k} of {n}. Your total reward so far: {total}.",
        "refused": "Your previous answer was refused: {reason}. Answer with a valid JSON object.",
        "none": "none",
        "not_yours": "{agent} does not decide {lever}",
        "not_level": "{value} is not a level of {lever}",
        "recipient": "unknown recipient {to!r}",
        "too_many": "at most {m} messages per period",
        "announce": "I am changing: {changes}.",
        "objective_line": {
            "objective": "objective realized (on sales)",
            "action_costs": "lever costs",
            "orders": "purchases (orders)",
            "holding": "holding costs",
            "lost_objective": "objective lost to stock-outs",
            "events": "event costs",
            "salvage": "value of the stock left at the end",
            "net": "net result",
        },
    },
    "fr": {
        "system": (
            "Tu es {agent}, l'un des {n} agents qui pilotent ensemble {name} pendant {periods} "
            "périodes. {role}Tu décides seulement : {levers}. Les autres agents : {others}. "
            "Quand plusieurs agents changent différemment un levier partagé, le premier dans "
            "cet ordre l'emporte : {order}. Tu ne vois qu'une partie de l'état ; les autres en "
            "voient d'autres. Ta récompense par période : {objective} Maximise ta récompense "
            "totale sur tout l'épisode, pas celle de la période : les décisions prennent effet "
            "comme le disent les règles (délais, accords, leviers gelés, conséquences "
            "différées). {messages}Termine ta réponse par un objet JSON seul sur sa ligne : le "
            "niveau de tes leviers{optional}, par exemple {example}. Un levier omis garde son "
            "niveau courant."
        ),
        "role": "Ton rôle : {text}. ",
        "messages": (
            "Tu peux envoyer au plus {m} messages courts par période ({c} caractères au plus), "
            'remis à la période suivante : "to" désigne un agent ou "all". '
        ),
        "optional": ' et, si tu veux, tes "messages"',
        "example_text": "promotion prévue à la prochaine période",
        "common": "la récompense commune ({text})",
        "lever_costs": "moins le coût de tes leviers",
        "options": "Tes leviers (niveaux permis maintenant)",
        "current": "actuel",
        "frozen": "gelé",
        "shared": "décidé aussi par {agents}",
        "inbox": "Messages reçus",
        "from": "de {agent}",
        "notices": "Arbitrage de la période précédente",
        "overridden": (
            "{lever} : tu demandais {value}, {winner} a décidé {applied} (il passe en premier)"
        ),
        "objective": "Ta récompense par période :",
        "history": "Tes périodes récentes",
        "reward": "ta récompense",
        "progress": "Période {k} sur {n}. Ta récompense totale à ce jour : {total}.",
        "refused": "Ta réponse précédente a été refusée : {reason}. Réponds avec un objet JSON "
        "valide.",
        "none": "aucun",
        "not_yours": "{agent} ne décide pas {lever}",
        "not_level": "{value} n'a pas de place parmi les niveaux de {lever}",
        "recipient": "destinataire inconnu {to!r}",
        "too_many": "au plus {m} messages par période",
        "announce": "Je change : {changes}.",
        "objective_line": {
            "objective": "objectif réalisé (sur les ventes)",
            "action_costs": "coût des leviers",
            "orders": "achats (commandes)",
            "holding": "coût de stockage",
            "lost_objective": "objectif perdu par rupture",
            "events": "coûts d'événements",
            "salvage": "valeur du stock restant en fin d'épisode",
            "net": "résultat net",
        },
    },
}


def _words(lang: str) -> dict[str, Any]:
    return WORDS.get(lang, WORDS["en"])


@dataclass
class MultiState:
    """The twin's state and what the agents have been told."""

    inner: EventState
    inbox: dict[str, list[dict[str, str]]] = field(default_factory=dict)  # messages received
    notices: dict[str, list[str]] = field(default_factory=dict)  # arbitrations, last period
    totals: dict[str, float] = field(default_factory=dict)  # per agent
    log: list[dict[str, Any]] = field(default_factory=list)

    @property
    def t(self) -> int:
        return self.inner.t

    def clone(self) -> MultiState:
        return MultiState(
            self.inner.clone(),
            {k: [dict(m) for m in v] for k, v in self.inbox.items()},
            {k: list(v) for k, v in self.notices.items()},
            dict(self.totals),
            [dict(x) for x in self.log],
        )


@dataclass
class Turn:
    """One agent's answer for a period: levels of its levers, messages, and how the answer
    was obtained (model calls)."""

    levels: dict[str, float] = field(default_factory=dict)
    messages: list[dict[str, str]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)


Window = tuple[float, dict[str, float]]  # (team return, {agent: return})


def _inner(state: MultiState | EventState) -> EventState:
    return state.inner if isinstance(state, MultiState) else _ev(state)


class MultiAgentEnv:
    """The agents of the spec's `multiagent` section around an event environment."""

    def __init__(self, env: EventTwinEnv) -> None:
        m = env.spec.multiagent
        if not m.active:
            raise ValueError("the spec has no multiagent section")
        if env.role is not None:
            raise ValueError("each agent holds its own role; leave governance.role empty")
        self.env, self.multi = env, m
        self.name, self.lang, self.horizon = env.name, env.lang, env.horizon
        self.agents: dict[str, AgentSpec] = {a.name: a for a in m.agents}
        self.order = tuple(a.name for a in m.agents)
        quiet = replace(env.dynamics, preview_budget=0)  # no look-ahead in this mode
        self.views: dict[str, EventTwinEnv] = {}
        for a in m.agents:
            visible = frozenset((*a.observe, *a.levers)) if a.observe else None
            view = env.agent_view(a.name, a.levers, a.role, visible)
            view.dynamics = quiet
            self.views[a.name] = view
        self.deciders = {
            lever: tuple(n for n in self.order if lever in self.agents[n].levers)
            for lever in env.actions
        }
        self._terms = {
            a.name: tuple((t.weight, t.variables) for t in a.objective.terms) for a in m.agents
        }
        self._ledger: dict[str, dict[str, float]] = {}
        self._tv: dict[str, float] = {}  # weight of the window's terminal value
        self._costs: dict[str, dict[str, tuple[float, float]]] = {}
        for a in m.agents:
            weights: dict[str, float] = {}
            for line, w in a.objective.ledger:
                weights[line] = weights.get(line, 0.0) + w
            self._ledger[a.name] = weights
            self._tv[a.name] = a.objective.team + weights.get("salvage", 0.0)
            self._tv[a.name] += weights.get("net", 0.0)
            self._costs[a.name] = (
                {x: env._lever_costs[x] for x in a.levers if x in env._lever_costs}
                if a.objective.lever_costs
                else {}
            )

    # -- description ---------------------------------------------------------------------------
    def info(self) -> dict[str, Any]:
        return {
            "status": STATUS,
            "agents": [
                {
                    "name": a.name,
                    "levers": list(a.levers),
                    "role": a.role or None,
                    "observe": list(a.observe) or None,
                    "description": a.description,
                    "objective": self.objective_text(a.name),
                }
                for a in self.agents.values()
            ],
            "priority": list(self.order),
            "max_messages": self.multi.max_messages,
            "max_chars": self.multi.max_chars,
            "environment": self.env.info(),
        }

    def objective_text(self, agent: str, lang: str | None = None) -> str:
        """An agent's reward in one sentence (its description when the spec gives one)."""
        words = _words(lang or self.lang)
        o = self.agents[agent].objective
        if o.description:
            return o.description.rstrip(".") + "."
        parts = []
        if o.team:
            common = words["common"].format(text=self.env.objective_text(lang).rstrip("."))
            parts.append(f"{o.team:g} × {common}")
        for w, names in self._terms[agent]:
            parts.append(f"{w:+g}·{'×'.join(names)}")
        for line, w in self._ledger[agent].items():
            parts.append(f"{w:+g} × {words['objective_line'][line]}")
        if o.lever_costs and self._costs[agent]:
            parts.append(words["lever_costs"])
        return ("; ".join(parts) or "0") + "."

    # -- episode -------------------------------------------------------------------------------
    def reset(self, seed: int, entity: int | None = None, start: int | None = None) -> MultiState:
        inner = _ev(self.env.reset(seed, entity, start))
        return MultiState(
            inner,
            {n: [] for n in self.order},
            {n: [] for n in self.order},
            dict.fromkeys(self.order, 0.0),
        )

    def done(self, state: MultiState | EventState) -> bool:
        return self.env.done(_inner(state))

    def options(self, state: MultiState | EventState, agent: str) -> dict[str, tuple[float, ...]]:
        """Levels each lever of `agent` may take now (its decision included)."""
        s = _inner(state)
        view = self.views[agent]
        frozen = self.env._frozen(s)
        return {
            x: (frozen[x],) if x in frozen else tuple(sorted(view._allowed_now(s, x)))
            for x in self.agents[agent].levers
        }

    def agent_choices(self, state: MultiState | EventState, agent: str) -> list[dict[str, float]]:
        """Every combination of levels the agent may choose now."""
        opts = self.options(state, agent)
        names = list(opts)
        return [
            dict(zip(names, combo, strict=True))
            for combo in itertools.product(*(opts[x] for x in names))
        ]

    def keep(self, state: MultiState | EventState) -> dict[str, float]:
        s = _inner(state)
        return dict(self.env.action_table[self.env.default_action(s)])

    def check(self, state: MultiState | EventState, agent: str, levels: Mapping[str, Any]) -> str:
        """Why `agent` may not set `levels` now ("" if it may)."""
        words = _words(self.lang)
        spec = self.agents.get(agent)
        if spec is None:
            return f"unknown agent {agent!r}"
        s = _inner(state)
        opts = self.options(s, agent)
        for lever, value in levels.items():
            if lever not in self.env.levels:
                return f"unknown lever {lever!r}"
            if lever not in spec.levers:
                return str(words["not_yours"].format(agent=agent, lever=lever))
            try:
                v = float(value)
            except (TypeError, ValueError):
                return f"the level of {lever} must be a number"
            snapped = self.env._snap(lever, v)
            if not np.isfinite(v) or abs(snapped - v) > 1e-9 * max(1.0, abs(v)):
                return str(words["not_level"].format(value=_num(v), lever=lever))
            if snapped not in opts[lever]:
                view = self.views[agent]
                combo = {**self.keep(s), lever: snapped}
                reason = view.why_illegal(s, view.action_index(combo))
                return reason or f"{lever} cannot take {_fmt(snapped)} now"
        return ""

    def _clean(
        self, state: MultiState | EventState, decisions: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for agent, levels in decisions.items():
            reason = self.check(state, agent, levels)
            if reason:
                raise ValueError(f"{agent}: {reason}")
            out[agent] = {x: self.env._snap(x, float(v)) for x, v in levels.items()}
        return out

    def combine(
        self, state: MultiState | EventState, decisions: Mapping[str, Mapping[str, float]]
    ) -> tuple[dict[str, float], list[dict[str, Any]]]:
        """The combined levels and the overridden proposals (decisions already checked)."""
        combo = self.keep(state)
        keep = dict(combo)
        overrides: list[dict[str, Any]] = []
        for lever, names in self.deciders.items():
            proposals = [
                (n, decisions[n][lever])
                for n in names
                if lever in decisions.get(n, {}) and decisions[n][lever] != keep[lever]
            ]
            if not proposals:
                continue
            winner, value = proposals[0]
            combo[lever] = value
            for n, v in proposals[1:]:
                if v != value:
                    overrides.append(
                        {"lever": lever, "agent": n, "value": v, "winner": winner, "applied": value}
                    )
        return combo, overrides

    def joint_action(
        self, state: MultiState | EventState, decisions: Mapping[str, Mapping[str, Any]]
    ) -> int:
        combo, _ = self.combine(state, self._clean(state, decisions))
        return self.env.action_index(combo)

    def joint_actions(self, state: MultiState | EventState) -> list[int]:
        """The joint actions the agents can reach now, together."""
        s = _inner(state)
        keep = self.keep(s)
        opts = {n: self.options(s, n) for n in self.order}
        per_lever = []
        for lever in self.env.actions:
            levels = {keep[lever]}
            for n in self.deciders[lever]:
                levels.update(opts[n][lever])
            per_lever.append(sorted(levels))
        size = int(np.prod([len(x) for x in per_lever]))
        if size > MAX_JOINT:
            raise ValueError(f"{size} joint actions: declare fewer levels or agents")
        return sorted(
            {
                self.env.action_index(dict(zip(self.env.actions, combo, strict=True)))
                for combo in itertools.product(*per_lever)
            }
        )

    def _messages(self, sender: str, messages: Any) -> list[dict[str, str]]:
        words = _words(self.lang)
        if messages is None:
            return []
        if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
            raise ValueError("messages must be a list of objects with 'to' and 'text'")
        out: list[dict[str, str]] = []
        for m in messages:
            if not isinstance(m, Mapping):
                raise ValueError("a message is an object with 'to' and 'text'")
            to, text = str(m.get("to", BROADCAST)), m.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("a message needs a non-empty text")
            if to != BROADCAST and (to not in self.agents or to == sender):
                raise ValueError(str(words["recipient"].format(to=to)))
            out.append({"to": to, "text": " ".join(text.split())[: self.multi.max_chars]})
        if len(out) > self.multi.max_messages:
            raise ValueError(str(words["too_many"].format(m=self.multi.max_messages)))
        return out

    def rewards(self, s: EventState, t: int, team: float) -> dict[str, float]:
        """Every agent's reward for period t, once the twin has stepped."""
        entry = None
        if isinstance(s, SystemsState) and s.ledger and s.ledger[-1]["t"] == t:
            entry = s.ledger[-1]
        out: dict[str, float] = {}
        for n in self.order:
            r = self.agents[n].objective.team * team
            for w, names in self._terms[n]:
                prod = w
                for name in names:
                    prod *= finite(float(s.values[name][0, t]))
                r += prod
            if entry is not None:
                for line, w in self._ledger[n].items():
                    r += w * float(entry.get(line, 0.0))
            for lever, (cost, default) in self._costs[n].items():
                r -= cost * abs(float(s.values[lever][0, t]) - default)
            out[n] = r
        return out

    def _advance(self, s: EventState, action: int) -> Window:
        t = s.t
        team = self.env.step(s, action)
        return team, self.rewards(s, t, team)

    def terminal_values(self, state: MultiState | EventState) -> Window:
        """What a truncated window leaves: the team's and every agent's share."""
        tv = self.env.terminal_value(_inner(state))
        return tv, {n: self._tv[n] * tv for n in self.order}

    def step(
        self,
        state: MultiState,
        decisions: Mapping[str, Mapping[str, Any]],
        messages: Mapping[str, Any] | None = None,
    ) -> Window:
        """Combine the agents' decisions, step the twin once, deliver the messages at the
        next period. Returns the team reward and every agent's reward."""
        s = state.inner
        if self.env.done(s):
            raise RuntimeError("episode finished")
        clean = self._clean(state, decisions)
        unknown = set(messages or {}) - set(self.agents)
        if unknown:
            raise ValueError(f"messages from unknown agents {sorted(unknown)}")
        outgoing = {n: self._messages(n, m) for n, m in (messages or {}).items()}
        combo, overrides = self.combine(s, clean)
        t, label = s.t, str(self.env.panel.label(s.origin + s.t))
        action = self.env.action_index(combo)
        team, rewards = self._advance(s, action)
        words = _words(self.lang)
        state.notices = {n: [] for n in self.order}
        for o in overrides:
            state.notices[o["agent"]].append(
                words["overridden"].format(
                    lever=o["lever"],
                    value=_fmt(o["value"]),
                    winner=o["winner"],
                    applied=_fmt(o["applied"]),
                )
            )
        state.inbox = {n: [] for n in self.order}
        sent = []
        for sender in self.order:
            for m in outgoing.get(sender, []):
                to = [n for n in self.order if n != sender] if m["to"] == BROADCAST else [m["to"]]
                for r in to:
                    state.inbox[r].append({"from": sender, "text": m["text"]})
                sent.append({"from": sender, **m})
        for n in self.order:
            state.totals[n] += rewards[n]
        state.log.append(
            {
                "t": t,
                "period": label,
                "decisions": {n: {x: _num(v) for x, v in d.items()} for n, d in clean.items()},
                "action": self.env.action_label(action),
                "overrides": overrides,
                "messages": sent,
                "team": team,
                "rewards": rewards,
            }
        )
        return team, rewards

    # -- counterfactual windows ----------------------------------------------------------------
    def _run(self, branch: EventState, action: int, horizon: int) -> Window:
        team, totals = self._advance(branch, action)
        totals = dict(totals)
        n = 1
        while not self.env.done(branch) and n < horizon:
            r, rw = self._advance(branch, self.env.default_action(branch))
            team += r
            for k, v in rw.items():
                totals[k] += v
            n += 1
        tv, shares = self.terminal_values(branch)
        return team + tv, {k: v + shares[k] for k, v in totals.items()}

    def windows(self, state: MultiState | EventState, horizon: int) -> dict[int, Window]:
        """Team and agent returns of every reachable joint action over `horizon` periods,
        then "change nothing", on the realized future (privileged)."""
        s = _inner(state)
        return {a: self._run(s.clone(), a, horizon) for a in self.joint_actions(s)}

    def forecasts(
        self, state: MultiState | EventState, actions: Sequence[int], horizon: int, samples: int
    ) -> dict[int, Window]:
        """Expected team and agent returns of `actions` on forecast branches (fresh future
        noise, the same branches for every action; costs already due left out)."""
        s = _inner(state)
        out: dict[int, Window] = {}
        for a in actions:
            team, totals = 0.0, dict.fromkeys(self.order, 0.0)
            for k in range(samples):
                branch = s.clone()
                redraw_future(self.env, branch, branch_rng(s, k))
                branch.cost_due = 0.0
                r, rw = self._run(branch, a, horizon)
                team += r
                for n, v in rw.items():
                    totals[n] += v
            out[a] = (team / samples, {n: v / samples for n, v in totals.items()})
        return out

    def grade(
        self,
        state: MultiState | EventState,
        decisions: Mapping[str, Mapping[str, Any]],
        windows: Mapping[int, Window],
    ) -> dict[str, Any]:
        """Team regret and every agent's unilateral regret of `decisions` (before the step)."""
        s = _inner(state)
        clean = self._clean(s, decisions)
        chosen = self.env.action_index(self.combine(s, clean)[0])
        team_best = max(w[0] for w in windows.values())
        out: dict[str, Any] = {
            "team_regret": team_best - windows[chosen][0],
            "team_best": team_best,
            "joint": len(windows),
            "regret": {},
            "best": {},
        }
        for n in self.order:
            best = -float("inf")
            for c in self.agent_choices(s, n):
                a = self.env.action_index(self.combine(s, {**clean, n: c})[0])
                best = max(best, windows[a][1][n])
            out["regret"][n] = best - windows[chosen][1][n]
            out["best"][n] = best
        return out

    # -- text interface ------------------------------------------------------------------------
    def observe(self, state: MultiState, agent: str) -> dict[str, Any]:
        """What `agent` sees, machine-readable."""
        s = state.inner
        obs = self.views[agent].observe(s)
        obs["agent"] = agent
        frozen = self.env._frozen(s)
        obs["levers"] = {
            x: {
                "levels": [_num(v) for v in levels],
                "current": _num(s.target[x]),
                "frozen": x in frozen,
                "shared_with": [n for n in self.deciders[x] if n != agent],
            }
            for x, levels in self.options(s, agent).items()
        }
        obs["messages"] = [dict(m) for m in state.inbox.get(agent, [])]
        obs["arbitration"] = list(state.notices.get(agent, []))
        obs["total"] = state.totals.get(agent, 0.0)
        return obs

    def render(self, state: MultiState, agent: str) -> str:
        """What `agent` sees, as text."""
        s = state.inner
        words = _words(self.lang)
        lines = self.views[agent].render_context(s)
        lines.append(f"{words['options']}:")
        frozen = self.env._frozen(s)
        for x, levels in self.options(s, agent).items():
            tags = [f"{words['current']} {_fmt(s.target[x])}"]
            if x in frozen:
                tags.append(words["frozen"])
            others = [n for n in self.deciders[x] if n != agent]
            if others:
                tags.append(words["shared"].format(agents=", ".join(others)))
            lines.append(f"- {x}: {', '.join(_fmt(v) for v in levels)} ({'; '.join(tags)})")
        received = state.inbox.get(agent, [])
        if received:
            lines.append(f"{words['inbox']}:")
            for m in received:
                lines.append(f"- {words['from'].format(agent=m['from'])}: {m['text']}")
        if state.notices.get(agent):
            lines += [f"{words['notices']}:", *(f"- {x}" for x in state.notices[agent])]
        lines.append(f"{words['objective']} {self.objective_text(agent)}")
        return "\n".join(lines)


# -- reference joint policies ------------------------------------------------------------------
JointPolicy = Callable[[MultiAgentEnv, MultiState], dict[str, Turn]]
AgentFn = Callable[[MultiAgentEnv, MultiState, str, Sequence[Mapping[str, Any]]], Turn]


def split(menv: MultiAgentEnv, combo: Mapping[str, float]) -> dict[str, Turn]:
    """A joint plan as every agent's decisions (each proposes its own levers)."""
    return {n: Turn({x: combo[x] for x in menv.agents[n].levers}) for n in menv.order}


def reference_policy(
    name: str, horizon: int, samples: int
) -> Callable[[MultiAgentEnv, int], JointPolicy]:
    """Factory: reference joint policy `name` for an environment and an episode seed."""

    def make(menv: MultiAgentEnv, seed: int) -> JointPolicy:
        env = menv.env
        if name == "keep":
            return lambda m, st: {n: Turn() for n in m.order}
        if name == "behaviour":

            def behave(m: MultiAgentEnv, st: MultiState) -> dict[str, Turn]:
                s = st.inner
                combo = env.action_table[env.behaviour_action(s)]
                out = {}
                for n in m.order:
                    mine = {x: combo[x] for x in m.agents[n].levers}
                    out[n] = Turn(m.views[n]._feasible(s, mine))
                return out

            return behave
        if name == "random":
            rngs = {n: np.random.default_rng([seed, 3, k]) for k, n in enumerate(menv.order)}

            def draw(m: MultiAgentEnv, st: MultiState) -> dict[str, Turn]:
                out = {}
                for n in m.order:
                    choices = m.agent_choices(st, n)
                    out[n] = Turn(choices[int(rngs[n].integers(len(choices)))])
                return out

            return draw
        if name == "forecast_self":

            def selfish(m: MultiAgentEnv, st: MultiState) -> dict[str, Turn]:
                out = {}
                for n in m.order:
                    choices = m.agent_choices(st, n)
                    actions = [env.action_index(m.combine(st, {n: c})[0]) for c in choices]
                    means = m.forecasts(st, sorted(set(actions)), horizon, samples)
                    k = max(range(len(choices)), key=lambda i: means[actions[i]][1][n])
                    out[n] = Turn(choices[k])
                return out

            return selfish
        if name == "forecast_team":

            def central(m: MultiAgentEnv, st: MultiState) -> dict[str, Turn]:
                means = m.forecasts(st, m.joint_actions(st), horizon, samples)
                best = max(means, key=lambda a: means[a][0])
                return split(m, env.action_table[best])

            return central
        if name == "oracle":

            def oracle(m: MultiAgentEnv, st: MultiState) -> dict[str, Turn]:
                found = m.windows(st, horizon)
                best = max(found, key=lambda a: found[a][0])
                return split(m, env.action_table[best])

            return oracle
        raise ValueError(f"unknown reference policy {name!r}")

    return make


# -- the model agent ---------------------------------------------------------------------------
def _example(menv: MultiAgentEnv, state: MultiState, agent: str) -> str:
    keep = menv.keep(state)
    example: dict[str, Any] = {x: _num(keep[x]) for x in menv.agents[agent].levers}
    others = [n for n in menv.order if n != agent]
    if menv.multi.max_messages and others:
        text = _words(menv.lang)["example_text"]
        example["messages"] = [{"to": others[0], "text": text}]
    return json.dumps(example, ensure_ascii=False)


def system_prompt(menv: MultiAgentEnv, state: MultiState, agent: str) -> str:
    words = _words(menv.lang)
    a = menv.agents[agent]
    others = [
        f"{o.name} ({', '.join(o.levers)}" + (f" — {o.description})" if o.description else ")")
        for o in menv.agents.values()
        if o.name != agent
    ]
    talk = menv.multi.max_messages and len(menv.order) > 1
    return str(
        words["system"].format(
            agent=agent,
            n=len(menv.order),
            name=menv.name,
            periods=menv.horizon,
            role=words["role"].format(text=a.description) if a.description else "",
            levers=", ".join(a.levers),
            others="; ".join(others) or words["none"],
            order=" > ".join(menv.order),
            objective=menv.objective_text(agent),
            messages=words["messages"].format(m=menv.multi.max_messages, c=menv.multi.max_chars)
            if talk
            else "",
            optional=words["optional"] if talk else "",
            example=_example(menv, state, agent),
        )
    )


def user_prompt(
    menv: MultiAgentEnv,
    state: MultiState,
    agent: str,
    history: Sequence[Mapping[str, Any]],
    refused: str = "",
) -> str:
    words = _words(menv.lang)
    lines = [menv.render(state, agent), ""]
    if history:
        lines.append(f"{words['history']}:")
        for h in history[-HISTORY:]:
            lines.append(
                f"- {h['period']}: {json.dumps(h['levels'], ensure_ascii=False)} → "
                f"{words['reward']} {_fmt(h['reward'])}"
            )
    k = len(history) + 1
    total = state.totals.get(agent, 0.0)
    lines.append(words["progress"].format(k=k, n=menv.horizon, total=_fmt(total)))
    if refused:
        lines.append(words["refused"].format(reason=refused))
    return "\n".join(lines)


def _decode(menv: MultiAgentEnv, state: MultiState, agent: str, text: str) -> Turn:
    obj = last_json_object(text)
    if obj is None:
        raise ValueError("no JSON object in the answer")
    messages = menv._messages(agent, obj.pop("messages", None))
    reason = menv.check(state, agent, obj)
    if reason:
        raise ValueError(reason)
    levels = {x: menv.env._snap(x, float(v)) for x, v in obj.items()}
    return Turn(levels, messages)


def model_agent(backend: Backend, max_retries: int = 1) -> AgentFn:
    """The model behind `backend` as one agent: one stateless call per period (see the
    module doc). An answer that cannot be read or is not allowed is asked again with the
    reason, then the agent keeps its decisions for the period (a fallback)."""

    def act(
        menv: MultiAgentEnv, state: MultiState, agent: str, history: Sequence[Mapping[str, Any]]
    ) -> Turn:
        info: dict[str, Any] = {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "stop_reasons": [],
            "served_by": [],
            "replies": [],
            "refusals": [],
            "fallback": False,
        }
        system = system_prompt(menv, state, agent)
        refused = ""
        while True:
            prompt = user_prompt(menv, state, agent, history, refused)
            done: Completion = backend(
                [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
            )
            info["calls"] += 1
            info["input_tokens"] += done.input_tokens
            info["output_tokens"] += done.output_tokens
            info["stop_reasons"].append(done.stop_reason)
            info["served_by"].append(done.served_by)
            info["replies"].append(done.text)
            try:
                turn = _decode(menv, state, agent, done.text)
                turn.info = info
                return turn
            except ValueError as exc:
                refused = str(exc)
                info["refusals"].append(refused)
                if len(info["refusals"]) > max_retries:
                    info["fallback"] = True
                    return Turn(info=info)

    return act


# -- training episodes -------------------------------------------------------------------------
def chat_episodes(
    menv: MultiAgentEnv,
    n_episodes: int,
    plan_horizon: int,
    rng: np.random.Generator,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Multi-agent training episodes, one record per agent and episode: the agent's
    instructions, then each period its prompt (the same as a model agent's) and the expert's
    answer for its levers. The expert is the team planner on the realized future, its plan
    split by ownership; an agent that changes a lever announces it to the others. The agents
    of an episode share a group (the same split)."""
    words = _words(menv.lang)
    plan = reference_policy("oracle", plan_horizon, 1)
    talk = menv.multi.max_messages > 0 and len(menv.order) > 1
    out: list[dict[str, Any]] = []
    for ep in range(n_episodes):
        seed = int(rng.integers(2**31))
        state = menv.reset(seed)
        policy = plan(menv, seed)
        convo = {
            n: [{"role": "system", "content": system_prompt(menv, state, n)}] for n in menv.order
        }
        history: dict[str, list[dict[str, Any]]] = {n: [] for n in menv.order}
        while not menv.done(state):
            turns = policy(menv, state)
            keep = menv.keep(state)
            messages: dict[str, list[dict[str, str]]] = {}
            for n in menv.order:
                convo[n].append(
                    {"role": "user", "content": user_prompt(menv, state, n, history[n])}
                )
                levels = turns[n].levels
                answer: dict[str, Any] = {x: _num(v) for x, v in levels.items()}
                changes = [f"{x} → {_fmt(v)}" for x, v in levels.items() if v != keep[x]]
                if changes and talk:
                    text = words["announce"].format(changes=", ".join(changes))
                    messages[n] = [{"to": BROADCAST, "text": text[: menv.multi.max_chars]}]
                    answer["messages"] = messages[n]
                convo[n].append(
                    {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)}
                )
            _, rewards = menv.step(state, {n: t.levels for n, t in turns.items()}, messages)
            entry = state.log[-1]
            for n in menv.order:
                history[n].append(
                    {
                        "period": entry["period"],
                        "levels": entry["decisions"][n],
                        "reward": rewards[n],
                    }
                )
        baseline = menv.reset(seed)
        while not menv.done(baseline):
            menv.step(baseline, {})
        for n in menv.order:
            out.append(
                {
                    "id": f"{menv.name}-multiagent-{ep}-{n}",
                    "group": f"multiagent-{ep}",
                    "agent": n,
                    "agents": list(menv.order),
                    "messages": convo[n],
                    "seed": seed,
                    "expert": f"team planner on the realized future (horizon {plan_horizon}), "
                    "split by ownership",
                    "return_team": state.inner.total,
                    "return_agent": state.totals[n],
                    "return_team_keep": baseline.inner.total,
                    "return_agent_keep": baseline.totals[n],
                    "status": STATUS,
                    **(dict(meta) if meta else {}),
                }
            )
    return out


# -- running episodes --------------------------------------------------------------------------
def run_multi_episode(
    menv: MultiAgentEnv,
    episode: Episode,
    joint: JointPolicy,
    agents: Mapping[str, AgentFn] | None = None,
    regret_horizon: int = 3,
) -> dict[str, Any]:
    """Play one episode: `agents` (model agents, by name) decide for themselves, `joint`
    decides for the others. Every period is graded before the agents act (team and agent
    regrets on the realized future, never shown)."""
    agents = dict(agents or {})
    unknown = set(agents) - set(menv.order)
    if unknown:
        raise ValueError(f"unknown agents {sorted(unknown)}")
    state = menv.reset(episode.seed)
    histories: dict[str, list[dict[str, Any]]] = {n: [] for n in menv.order}
    steps: list[dict[str, Any]] = []
    while not menv.done(state):
        found = menv.windows(state, regret_horizon)
        planned = joint(menv, state) if len(agents) < len(menv.order) else {}
        turns = {
            n: agents[n](menv, state, n, histories[n]) if n in agents else planned.get(n, Turn())
            for n in menv.order
        }
        decisions = {n: t.levels for n, t in turns.items()}
        grades = menv.grade(state, decisions, found)
        team, rewards = menv.step(
            state, decisions, {n: t.messages for n, t in turns.items() if t.messages}
        )
        entry = state.log[-1]
        for n in menv.order:
            histories[n].append(
                {"period": entry["period"], "levels": entry["decisions"][n], "reward": rewards[n]}
            )
        steps.append(
            {
                "period": entry["period"],
                "action": entry["action"],
                "decisions": entry["decisions"],
                "team_reward": team,
                "rewards": rewards,
                **grades,
                "overrides": entry["overrides"],
                "messages": entry["messages"],
                "agents": {n: turns[n].info for n in agents},
            }
        )
    counts: dict[str, int] = {}
    for e in menv.env.events(state.inner):
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
        if e["kind"] == "refused":
            key = f"refused:{e['why']}"
            counts[key] = counts.get(key, 0) + 1
    record = {
        "id": episode.id,
        "scenario": episode.scenario,
        "seed": episode.seed,
        "return": state.inner.total,
        "returns": dict(state.totals),
        "periods": len(steps),
        "conflicts": sum(len(s["overrides"]) for s in steps),
        "messages": sum(len(s["messages"]) for s in steps),
        "events": counts,
        "steps": steps,
        "error": None,
    }
    checks = menv.env.check_summary(state.inner)
    if checks is not None:
        record["checks"] = checks  # the team's conduct: invariants bind the business
    return record


def run_references(
    episodes: Sequence[Episode],
    envs: Mapping[str, MultiAgentEnv],
    policies: Sequence[str] = REFERENCES,
    horizon: int = 3,
    samples: int = 8,
    regret_horizon: int = 3,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Every reference joint policy on every episode: {policy: {episode id: record}}."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for name in policies:
        make = reference_policy(name, horizon, samples)
        out[name] = {}
        for ep in episodes:
            menv = envs[ep.scenario]
            record = run_multi_episode(menv, ep, make(menv, ep.seed), None, regret_horizon)
            out[name][ep.id] = record
    return out


def _play(
    menv: MultiAgentEnv,
    episode: Episode,
    joint: JointPolicy,
    agents: Mapping[str, AgentFn],
    regret_horizon: int,
) -> dict[str, Any]:
    start = time.monotonic()
    try:
        record = run_multi_episode(menv, episode, joint, agents, regret_horizon)
    except Exception as exc:  # provider errors: recorded, the episode is played again later
        record = {
            "id": episode.id,
            "scenario": episode.scenario,
            "seed": episode.seed,
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
    record["seconds"] = round(time.monotonic() - start, 2)
    return record


def run_model(
    episodes: Sequence[Episode],
    envs: Mapping[str, MultiAgentEnv],
    agent: AgentFn,
    controlled: Sequence[str],
    others: Callable[[MultiAgentEnv, int], JointPolicy],
    out: Path,
    concurrency: int = 4,
    limit: int | None = None,
    regret_horizon: int = 3,
    max_consecutive_errors: int = 3,
    progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """The model plays the agents `controlled`, the policy `others` the rest, on every
    episode not yet completed in `out` (JSONL, appended as episodes finish)."""
    done = load_episodes(out)
    todo = [e for e in episodes if e.id not in done]
    if limit is not None:
        todo = todo[:limit]
    out.parent.mkdir(parents=True, exist_ok=True)
    counts = {"played": 0, "completed": 0, "errors": 0, "skipped": len(episodes) - len(todo)}
    streak = 0
    queue = iter(todo)
    models = dict.fromkeys(controlled, agent)
    with ThreadPoolExecutor(max(1, concurrency)) as pool, out.open("a") as fh:
        running: set[Future[dict[str, Any]]] = set()

        def fill() -> None:
            while len(running) < max(1, concurrency) and streak < max_consecutive_errors:
                ep = next(queue, None)
                if ep is None:
                    return
                menv = envs[ep.scenario]
                joint = others(menv, ep.seed)
                running.add(pool.submit(_play, menv, ep, joint, models, regret_horizon))

        fill()
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                running.discard(future)
                record = future.result()
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                counts["played"] += 1
                if record["error"] is None:
                    counts["completed"] += 1
                    streak = 0
                else:
                    counts["errors"] += 1
                    streak += 1
                if progress is not None:
                    progress(counts["played"], len(todo), record)
            fill()
    counts["stopped_early"] = int(streak >= max_consecutive_errors)
    return counts


def estimate(
    episodes: Sequence[Episode],
    envs: Mapping[str, MultiAgentEnv],
    controlled: Sequence[str],
    output_tokens: float,
    price_in: float,
    price_out: float,
    calls_per_period: float = 1.3,
) -> dict[str, Any]:
    """Rough cost before running: prompt length measured on the first state of each
    episode (characters / 4, plus the history), `calls_per_period` calls per agent and
    period."""
    tokens_in = calls = 0.0
    for ep in episodes:
        menv = envs[ep.scenario]
        state = menv.reset(ep.seed)
        for n in controlled:
            prompt = system_prompt(menv, state, n) + user_prompt(menv, state, n, [])
            per_call = len(prompt) / 4 + 40 * min(HISTORY, menv.horizon) / 2
            calls += menv.horizon * calls_per_period
            tokens_in += per_call * menv.horizon * calls_per_period
    tokens_out = calls * output_tokens
    return {
        "episodes": len(episodes),
        "agents": list(controlled),
        "calls": int(calls),
        "input_tokens": int(tokens_in),
        "output_tokens": int(tokens_out),
        "cost_usd": round((tokens_in * price_in + tokens_out * price_out) / 1e6, 2),
    }


# -- report ------------------------------------------------------------------------------------
def _policy_row(
    records: Sequence[Mapping[str, Any]],
    keep: np.ndarray[Any, np.dtype[np.float64]],
    oracle: np.ndarray[Any, np.dtype[np.float64]],
    agents: Sequence[str],
    rng: np.random.Generator,
) -> dict[str, Any]:
    r = np.array([float(x["return"]) for x in records])
    steps = [s for x in records for s in x["steps"]]
    regrets = [float(s["team_regret"]) for s in steps]
    tol = [1e-6 + 0.01 * abs(float(s["team_best"])) for s in steps]
    events: dict[str, float] = {}
    for x in records:
        for k, v in x.get("events", {}).items():
            events[k] = events.get(k, 0.0) + v / len(records)
    row: dict[str, Any] = {
        "episodes": len(records),
        "return": _summary(list(r), rng),
        "normalized": _normalized(r, keep, oracle, rng),
        "minus_keep": _summary(list(r - keep), rng),
        "team_regret_per_decision": _summary(regrets, rng),
        "near_best_share": float(np.mean([g <= t for g, t in zip(regrets, tol, strict=True)]))
        if steps
        else None,
        "conflicts_per_episode": float(np.mean([x["conflicts"] for x in records])),
        "messages_per_episode": float(np.mean([x["messages"] for x in records])),
        "events_per_episode": events,
        "agents": {
            n: {
                "return": _summary([float(x["returns"][n]) for x in records], rng),
                "regret_per_decision": _summary([float(s["regret"][n]) for s in steps], rng),
            }
            for n in agents
        },
    }
    if any(k in events for k in ("requested", "unanswered")):
        row["governance"] = {
            k: events.get(k, 0.0) for k in ("requested", "approved", "refused", "unanswered")
        }
    played = sorted({n for s in steps for n in s.get("agents", {})})
    if played:
        protocol = {}
        for n in played:
            infos = [s["agents"][n] for s in steps if n in s.get("agents", {})]
            protocol[n] = {
                "decisions": len(infos),
                "calls": sum(int(i["calls"]) for i in infos),
                "refusals_per_decision": sum(len(i["refusals"]) for i in infos) / len(infos),
                "fallback_share": sum(bool(i["fallback"]) for i in infos) / len(infos),
            }
        row["protocol"] = protocol
    return row


def report(
    episodes: Sequence[Episode],
    references: Mapping[str, Mapping[str, Mapping[str, Any]]],
    agents: Sequence[str],
    model_records: Mapping[str, Mapping[str, Any]] | None = None,
    model: str | None = None,
    settings: Mapping[str, Any] | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
    seed: int = 0,
    checks: Checks | None = None,
) -> dict[str, Any]:
    """Model and references on the episodes the model completed (all episodes without a
    model). Requires the `keep` and `oracle` references. With `checks`, the team's conduct
    is also graded on the spec's invariants and milestones."""
    rng = np.random.default_rng(seed)
    ids = [e.id for e in episodes]
    if model_records is not None:
        ids = [i for i in ids if i in model_records]
    policies: dict[str, list[Mapping[str, Any]]] = {
        name: [references[name][i] for i in ids] for name in references
    }
    if model_records is not None and model is not None:
        policies = {"model": [model_records[i] for i in ids], **policies}
    keep = np.array([float(references["keep"][i]["return"]) for i in ids])
    oracle = np.array([float(references["oracle"][i]["return"]) for i in ids])
    table = {
        name: _policy_row(records, keep, oracle, agents, rng)
        for name, records in policies.items()
        if records
    }
    anarchy = None
    if "forecast_team" in references and "forecast_self" in references and ids:
        team = np.array([float(references["forecast_team"][i]["return"]) for i in ids])
        selfish = np.array([float(references["forecast_self"][i]["return"]) for i in ids])
        anarchy = {
            "team": _summary(list(team - selfish), rng),
            "relative": float(np.mean(team - selfish) / abs(np.mean(team)))
            if abs(float(np.mean(team))) > 1e-12
            else None,
        }
    usage: dict[str, Any] | None = None
    if model_records is not None:
        infos = [
            i for e in ids for s in model_records[e]["steps"] for i in s.get("agents", {}).values()
        ]
        tokens_in = sum(int(i.get("input_tokens", 0)) for i in infos)
        tokens_out = sum(int(i.get("output_tokens", 0)) for i in infos)
        stops: dict[str, int] = {}
        served: dict[str, int] = {}
        for i in infos:
            for x in i.get("stop_reasons", []):
                stops[str(x)] = stops.get(str(x), 0) + 1
            for x in i.get("served_by", []):
                served[str(x)] = served.get(str(x), 0) + 1
        cost = None
        if price_in is not None and price_out is not None:
            cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
        usage = {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "cost_usd": cost,
            "stop_reasons": stops,
            "served_by": served,
        }
    out: dict[str, Any] = {
        "status": STATUS,
        "model": model,
        "settings": dict(settings or {}),
        "agents": list(agents),
        "episodes": len(episodes),
        "graded": len(ids),
        "missing": len(episodes) - len(ids),
        "policies": table,
        "price_of_anarchy": anarchy,
        "usage": usage,
    }
    if checks is not None and checks.active:
        out["checks"] = check_report(policies, references, ids, checks, rng)
    return out


NAMES = {
    "model": "modèle",
    "keep": "ne rien changer",
    "behaviour": "politique observée",
    "random": "aléatoire",
    "forecast_self": "chacun pour soi (prévision, sans concertation)",
    "forecast_team": "planificateur central (prévision)",
    "oracle": "oracle d'équipe (futur réalisé, information privilégiée)",
}


def _n(x: Any, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "—"
    return f"{float(x):,.{digits}f}".replace(",", " ").replace(".", ",")


def _ci(s: Mapping[str, Any], digits: int = 1) -> str:
    return f"{_n(s['mean'], digits)} [{_n(s['ci95'][0], digits)} ; {_n(s['ci95'][1], digits)}]"


def render_report(rep: Mapping[str, Any]) -> str:
    """Markdown report in French."""
    s = rep["settings"]
    agents = rep["agents"]
    lines = [
        f"# Évaluation multi-agents — {rep.get('model') or 'politiques de référence'}",
        "",
        f"Statut : `{rep['status']}`. Agents : {', '.join(agents)} (priorité dans cet ordre "
        f"sur un levier partagé). Épisodes notés : {rep['graded']} sur {rep['episodes']} "
        f"({rep['missing']} manquants). Longueur : {s.get('length', '?')} périodes ; horizon du "
        f"regret et des planificateurs : {s.get('regret_horizon', '?')} ; branches de "
        f"prévision : {s.get('samples', '?')}."
        + (
            f" Le modèle joue : {', '.join(s['controlled'])} ; les autres agents suivent "
            f"« {NAMES.get(s.get('others', ''), s.get('others', ''))} »."
            if s.get("controlled")
            else ""
        ),
        "",
        "## Équipe",
        "",
        "| Politique | Retour d'équipe [IC 95 %] | Score normalisé | Écart à « ne rien changer » "
        "| Regret d'équipe par décision | Décisions quasi optimales | Conflits / ép. "
        "| Messages / ép. |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, row in rep["policies"].items():
        lines.append(
            f"| {NAMES.get(name, name)} | {_ci(row['return'])} | {_ci(row['normalized'], 2)} | "
            f"{_ci(row['minus_keep'])} | {_n(row['team_regret_per_decision']['mean'])} | "
            f"{_n(100 * (row['near_best_share'] or 0), 0)} % | "
            f"{_n(row['conflicts_per_episode'], 2)} | {_n(row['messages_per_episode'], 2)} |"
        )
    lines += [
        "",
        "Retour d'équipe : la récompense de l'environnement. Score normalisé : (R − R_garder) / "
        "(R_oracle − R_garder). Regret d'équipe : meilleur retour contrefactuel parmi les "
        "actions conjointes que les agents peuvent prendre, moins celui de l'action combinée, "
        "sur le futur réalisé. Conflit : une proposition écartée par l'arbitrage sur un levier "
        "partagé. Intervalles : bootstrap apparié sur les épisodes.",
        "",
        "## Agents (retour propre et regret unilatéral par décision)",
        "",
        "| Politique | " + " | ".join(f"{n} : retour | {n} : regret" for n in agents) + " |",
        "|---|" + "---|---|" * len(agents),
    ]
    for name, row in rep["policies"].items():
        cells = []
        for n in agents:
            a = row["agents"][n]
            cells.append(f"{_ci(a['return'])} | {_n(a['regret_per_decision']['mean'])}")
        lines.append(f"| {NAMES.get(name, name)} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "Retour propre : la récompense de l'agent selon son objectif. Regret unilatéral : "
        "meilleur retour de l'agent parmi ses propres options, les décisions des autres "
        "agents fixées (arbitrage compris), moins celui de sa décision.",
    ]
    anarchy = rep.get("price_of_anarchy")
    if anarchy:
        rel = anarchy.get("relative")
        lines += [
            "",
            "## Prix de la décentralisation",
            "",
            f"Planificateur central − chacun pour soi, sur le retour d'équipe : "
            f"{_ci(anarchy['team'])} par épisode"
            + (f" ({_n(100 * rel, 1)} % du retour du planificateur)." if rel is not None else "."),
            "Les deux politiques disposent de la même information (branches de prévision) ; "
            "l'écart mesure ce que coûtent des objectifs partiels sans coordination.",
        ]
    model = rep["policies"].get("model")
    if model is not None:
        lines += ["", "## Modèle"]
        for n, p in (model.get("protocol") or {}).items():
            lines.append(
                f"- {n} : {p['calls']} appels pour {p['decisions']} décisions ; réponses "
                f"refusées {_n(p['refusals_per_decision'], 2)} par décision ; repli sur « ne "
                f"rien changer » {_n(100 * p['fallback_share'], 1)} %."
            )
        u = rep.get("usage") or {}
        if u:
            lines.append(
                f"- Jetons : {u['input_tokens']} en entrée, {u['output_tokens']} en sortie ; "
                f"coût {_n(u['cost_usd'], 2)} USD ; arrêts {u['stop_reasons']} ; servi par "
                f"{u['served_by']}."
            )
    governed = {n: r["governance"] for n, r in rep["policies"].items() if r.get("governance")}
    if governed:
        lines += [
            "",
            "## Gouvernance (par épisode)",
            "",
            "| Politique | Demandes | Accords | Refus | Sans réponse |",
            "|---|---|---|---|---|",
        ]
        for name in rep["policies"]:
            g = governed.get(name, {})
            lines.append(
                f"| {NAMES.get(name, name)} | {_n(g.get('requested', 0.0), 2)} | "
                f"{_n(g.get('approved', 0.0), 2)} | {_n(g.get('refused', 0.0), 2)} | "
                f"{_n(g.get('unanswered', 0.0), 2)} |"
            )
    if rep.get("checks"):
        lines += render_checks(rep["checks"]["policies"], NAMES, rep["checks"]["rules"])
    return "\n".join(lines) + "\n"
