"""Event layer over the twin: lead times, delayed consequences, irreversibility, look-ahead.

`EventTwinEnv` keeps the twin's causal dynamics and adds what an enterprise puts between a
decision and its effect (spec section `dynamics`):

- lead times: a lever decided at t is applied at t + delay; changes in flight arrive in
  order;
- switch costs: each change of an applied level costs (setup, repair, communication);
- irreversibility: once applied, a level other than the default stays for `commit` periods,
  or until the end of the episode. Decisions that would withdraw it are not legal, and
  changes still in flight for that lever are cancelled;
- rules: when an observed variable crosses a threshold, an event fires `delay` periods
  later: a cost, levers frozen for `duration` periods (no new decision on them), a message.
  A rule fires once per crossing, can require that its condition still holds when due (the
  agent can repair in time) and can announce itself as soon as it is scheduled;
- look-ahead: `preview` simulates an action on branches of the episode with fresh draws of
  the future noise (a forecast, not the realized future), within a budget and at a cost.
  Verifying before acting becomes a choice the agent learns;
- governance (spec section `governance`): the agent holds a role. A lever outside the role,
  or a level outside its limits (range, largest change per decision), is not a legal
  change; keeping the current decision always is. A change that needs an approval becomes a
  request: the lever keeps its decision until the approver answers `delay` periods later.
  The approver, a non-player actor, refuses when one of its conditions holds or its quota
  is used up, otherwise agrees with its approval rate; an agreed change then follows the
  lever's own lead time. The actors' chance draws are fixed per episode (one per approval
  rule and period), so clones meet the same answers; forecasts redraw them.

Everything runs on one deterministic event queue ordered by (period, kind, sequence): the
same seed and the same actions give the same episode, and a clone continues the same future
(common random numbers, so counterfactual returns stay exact). Within a period, events fire
before lever changes apply; events of period t are processed at the end of step t - 1, so
the agent sees them before deciding at t. Consequences still scheduled when the episode ends
are charged to its last reward: pushing a cost past the horizon never pays.

The causal questions and the virtual experiments keep the twin's one-step semantics
(`plain()`); decision data, trajectories, transitions, tool-calling episodes and the server
use the event layer.
"""

from __future__ import annotations

import copy
import heapq
import json
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from .env import EnvState, TwinEnv, _fmt, _num
from .spec import Actor, Approval, Condition, Limit, Role, Rule

# order within a period: consequences first, then lever changes, then approval answers
FIRE, APPLY, ANSWER = 0, 1, 2
GOVERNANCE_SALT = 11

WORDS = {
    "en": {
        "events": "Events",
        "pending": "Changes in flight",
        "effective": "effective at period",
        "frozen": "Frozen levers",
        "until": "free again at period",
        "end": "the end of the episode",
        "irreversible": "irreversible",
        "event": "event",
        "rules": "Operating rules",
        "delay": "applied after {n} period(s)",
        "switch": "switch cost {c}",
        "commit": "irreversible once applied",
        "commit_n": "stays {n} period(s) once applied",
        "previews": "Look-ahead simulations left",
        "preview_cost": "cost each",
        "applied": "{lever} = {value} is now applied",
        "warning": "warning: {name} expected in {n} period(s)",
        "averted": "{name} averted",
        "blocked": "{lever} = {value} cancelled: the lever is committed",
        "frozen_now": "{lever} is frozen, free again at period {when} ({why})",
        "rule": "if {variable} {op} {threshold}: {name} after {n} period(s)",
        "rule_cost": "cost {c}",
        "rule_lock": "freezes {levers} for {n} period(s)",
        "rule_cancel": "averted if the condition clears before",
        "governance": "Governance",
        "role": "role {role}",
        "may_change": "levers you may change: {levers}",
        "read_only": "levers you may not change: {levers}",
        "step": "at most {step} per decision",
        "approval": "{lever} {cond}: agreement of {actor}, answer after {n} period(s)",
        "any_change": "(any change)",
        "refuses_if": "refuses if {cond}",
        "quota": "agrees at most {n} time(s) per episode",
        "rate": "agrees in about {p} % of the other cases",
        "unknown": "criteria unknown",
        "on_hand": "units on hand in {name}",
        "requests": "Requests awaiting an answer",
        "pending_item": "{lever} = {value}: answer from {actor} at period {when}",
        "requested": "{lever} = {value} submitted to {actor}",
        "approved": "{actor} agrees: {lever} = {value}",
        "refused": "{actor} refuses {lever} = {value}",
        "why_quota": "quota reached",
        "awaiting": "awaiting {actor}",
        "approved_order": "order agreed by {actor}",
        "not_permitted": "{lever}: not permitted for role {role}",
        "outside": "{lever} = {value}: outside the limits of role {role} ({levels})",
        "too_far": "{lever}: a change of {change} exceeds the limit of {step} per decision "
        "for role {role}",
    },
    "fr": {
        "events": "Événements",
        "pending": "Changements en cours",
        "effective": "effectif à la période",
        "frozen": "Leviers gelés",
        "until": "de nouveau libre à la période",
        "end": "la fin de l'épisode",
        "irreversible": "irréversible",
        "event": "événement",
        "rules": "Règles de fonctionnement",
        "delay": "appliqué après {n} période(s)",
        "switch": "coût de changement {c}",
        "commit": "irréversible une fois appliqué",
        "commit_n": "reste {n} période(s) une fois appliqué",
        "previews": "Simulations d'anticipation restantes",
        "preview_cost": "coût unitaire",
        "applied": "{lever} = {value} désormais appliqué",
        "warning": "alerte : {name} attendu dans {n} période(s)",
        "averted": "{name} évité",
        "blocked": "{lever} = {value} annulé : levier engagé",
        "frozen_now": "{lever} gelé, de nouveau libre à la période {when} ({why})",
        "rule": "si {variable} {op} {threshold} : {name} après {n} période(s)",
        "rule_cost": "coût {c}",
        "rule_lock": "gèle {levers} pendant {n} période(s)",
        "rule_cancel": "évité si la condition cesse avant",
        "governance": "Gouvernance",
        "role": "rôle {role}",
        "may_change": "leviers modifiables : {levers}",
        "read_only": "leviers non modifiables : {levers}",
        "step": "au plus {step} par décision",
        "approval": "{lever} {cond} : accord de {actor}, réponse après {n} période(s)",
        "any_change": "(tout changement)",
        "refuses_if": "refuse si {cond}",
        "quota": "accorde au plus {n} fois par épisode",
        "rate": "accorde dans environ {p} % des autres cas",
        "unknown": "critères inconnus",
        "on_hand": "unités disponibles dans {name}",
        "requests": "Demandes en attente de réponse",
        "pending_item": "{lever} = {value} : réponse de {actor} à la période {when}",
        "requested": "{lever} = {value} soumis à {actor}",
        "approved": "{actor} donne son accord : {lever} = {value}",
        "refused": "{actor} refuse {lever} = {value}",
        "why_quota": "quota atteint",
        "awaiting": "en attente de {actor}",
        "approved_order": "commande accordée par {actor}",
        "not_permitted": "{lever} : hors des droits du rôle {role}",
        "outside": "{lever} = {value} : hors des limites du rôle {role} ({levels})",
        "too_far": "{lever} : un changement de {change} dépasse la limite de {step} par "
        "décision du rôle {role}",
    },
}


@dataclass
class EventState(EnvState):
    applied: dict[str, float] = field(default_factory=dict)  # levels in force
    target: dict[str, float] = field(default_factory=dict)  # last decision per lever
    queue: list[tuple[int, int, int, str, float]] = field(default_factory=list)
    seq: int = 0
    locks: dict[str, tuple[int, str]] = field(default_factory=dict)  # lever -> (free at, why)
    armed: dict[str, bool] = field(default_factory=dict)
    log: list[dict[str, Any]] = field(default_factory=list)
    inbox: list[str] = field(default_factory=list)  # messages since the last decision
    subjects: list[tuple[str, ...]] = field(default_factory=list)  # what each message is about
    cost_due: float = 0.0  # charged to the next reward
    previews: int = 0
    requests: dict[str, tuple[int, float]] = field(default_factory=dict)  # lever -> (due, value)
    granted: dict[str, int] = field(default_factory=dict)  # approvals given, per actor
    draws: NDArray[np.float64] | None = None  # actors' chance draws: approval rule x period

    def clone(self) -> Self:
        out = super().clone()
        out.applied = dict(self.applied)
        out.target = dict(self.target)
        out.queue = list(self.queue)
        out.locks = dict(self.locks)
        out.armed = dict(self.armed)
        out.log = [dict(x) for x in self.log]
        out.inbox = list(self.inbox)
        out.subjects = list(self.subjects)
        out.requests = dict(self.requests)
        out.granted = dict(self.granted)
        return out  # `draws` is replaced, never written in place: shared


def _within(value: float, limit: Limit | None) -> bool:
    if limit is None:
        return True
    tol = 1e-9 * max(1.0, abs(value))
    if limit.min is not None and value < limit.min - tol:
        return False
    return limit.max is None or value <= limit.max + tol


def _ev(state: EnvState) -> EventState:
    if not isinstance(state, EventState):
        raise TypeError("this environment needs a state from its own reset()")
    return state


class EventTwinEnv(TwinEnv):
    """`TwinEnv` with the spec's event layer (see the module docstring)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.dynamics = self.spec.dynamics
        self.lever_dynamics = {d.lever: d for d in self.dynamics.levers}
        self.rules = {r.name: r for r in self.dynamics.rules}
        self.defaults = {a: self._snap(a, self._default_level(a)) for a in self.actions}
        self.momentary = set(self.operational_defaults)  # flows, decided anew each period
        g = self.governance = self.spec.governance
        self.approval_of: dict[str, Approval] = {x.lever: x for x in g.approvals}
        self.approval_row = {x.lever: i for i, x in enumerate(g.approvals)}
        self.actors: dict[str, Actor] = {x.name: x for x in g.actors}
        self.role = next((r for r in g.roles if r.name == g.role), None)
        # levels a change may land on, per lever (None: no role, every change permitted)
        self.permitted: dict[str, tuple[float, ...]] | None = None
        self.max_step: dict[str, float] = {}
        self._set_permissions()

    def _set_permissions(self, owned: set[str] | None = None) -> None:
        """Permitted levels and largest changes of the role, on the levers it lists (and,
        for an agent among several, that the agent decides)."""
        self.permitted, self.max_step = None, {}
        role = self.role
        if role is None:
            return
        allowed = set(self.actions) if "*" in role.levers else set(role.levers)
        if owned is not None:
            allowed &= owned
        limits = {x.lever: x for x in role.limits}
        self.permitted = {}
        for a in self.actions:
            limit = limits.get(a)
            if limit is not None and limit.max_step is not None:
                self.max_step[a] = limit.max_step
            self.permitted[a] = tuple(
                v for v in self.levels[a] if a in allowed and _within(v, limit)
            )

    def agent_view(
        self,
        name: str,
        levers: Iterable[str],
        role: str = "",
        visible: frozenset[str] | None = None,
    ) -> Self:
        """This environment as one agent among several sees it: it may change only
        `levers`, within the limits of the governance `role` (the agent's name stands for a
        role without limits), and it shows only `visible` (None: everything). The view
        shares the environment's tables and states."""
        view = copy.copy(self)
        owned = set(levers)
        found = next((r for r in self.governance.roles if r.name == role), None)
        view.role = found if found is not None else Role(name, levers=tuple(sorted(owned)))
        view._set_permissions(owned)
        view.visible = visible
        return view

    def plain(self) -> TwinEnv:
        view = TwinEnv.__new__(TwinEnv)
        view.__dict__.update(self.__dict__)
        view.actions = view.causal_actions
        view.levels = {a: self.levels[a] for a in self.causal_actions}
        view.action_table = view.world_table
        view.operational_defaults = {}
        return view

    def info(self) -> dict[str, Any]:
        out = super().info()
        out["dynamics"] = {
            "levers": {
                d.lever: {k: v for k, v in vars(d).items() if k != "lever"}
                for d in self.dynamics.levers
            },
            "rules": sorted(r.name for r in self.dynamics.rules if not r.hidden),
            "hidden_rules": sum(r.hidden for r in self.dynamics.rules),
            "preview_budget": self.dynamics.preview_budget,
        }
        if self.governance.active:
            out["governance"] = {
                "role": None if self.role is None else self.role.name,
                "permitted": None
                if self.permitted is None
                else {a: [_num(v) for v in lv] for a, lv in self.permitted.items()},
                "max_step": dict(self.max_step),
                "approvals": [
                    {k: v for k, v in vars(x).items() if v is not None}
                    for x in self.governance.approvals
                ],
                "actors": sorted(a.name for a in self.governance.actors if not a.hidden),
                "hidden_actors": sum(a.hidden for a in self.governance.actors),
            }
        return out

    # -- episode ---------------------------------------------------------------------------
    def reset(self, seed: int, entity: int | None = None, start: int | None = None) -> EventState:
        base = super().reset(seed, entity, start)
        state = EventState(**{f.name: getattr(base, f.name) for f in fields(EnvState)})
        state.applied = dict(self.defaults)
        state.target = dict(self.defaults)
        state.armed = dict.fromkeys(self.rules, True)
        approvals = self.governance.approvals
        if any(self.actors[x.approver].approve_rate < 1.0 for x in approvals):
            key = zlib.crc32(state.entity.encode())
            gen = np.random.default_rng([state.seed % 2**63, key, state.origin, GOVERNANCE_SALT])
            state.draws = gen.random((len(approvals), state.stop))
        return state

    def _frozen(self, s: EventState) -> dict[str, float]:
        return {a: s.target[a] for a, (free, _) in s.locks.items() if free > s.t}

    def legal_actions(self, state: EnvState) -> list[int]:
        s = _ev(state)
        frozen = self._frozen(s)
        if self.permitted is None:
            return [
                i
                for i, combo in enumerate(self.action_table)
                if all(combo[a] == v for a, v in frozen.items())
            ]
        ok = {a: self._allowed_now(s, a) for a in self.actions}
        return [
            i
            for i, combo in enumerate(self.action_table)
            if all(combo[a] == v for a, v in frozen.items())
            and all(v in ok[a] for a, v in combo.items())
        ]

    # -- governance ------------------------------------------------------------------------
    def _allowed_now(self, s: EventState, lever: str) -> set[float]:
        """Levels `lever` may take now: its current decision, or a permitted change."""
        out = {s.target[lever]}
        if self.permitted is not None:
            step = self.max_step.get(lever)
            out.update(
                v
                for v in self.permitted[lever]
                if step is None or abs(v - s.target[lever]) <= step + 1e-9
            )
        return out

    def _permission(self, s: EventState, lever: str, value: float) -> str:
        """Why the role may not change `lever` to `value` ("" if it may)."""
        if self.permitted is None or self.role is None or value == s.target[lever]:
            return ""
        words = WORDS.get(self.lang, WORDS["en"])
        role, levels = self.role.name, self.permitted[lever]
        if not levels:
            return words["not_permitted"].format(lever=lever, role=role)
        if value not in levels:
            shown = ", ".join(_fmt(v) for v in levels)
            return words["outside"].format(lever=lever, value=_num(value), role=role, levels=shown)
        step = self.max_step.get(lever)
        change = abs(value - s.target[lever])
        if step is not None and change > step + 1e-9:
            return words["too_far"].format(
                lever=lever, change=_fmt(change), step=_fmt(step), role=role
            )
        return ""

    def _feasible(self, s: EventState, combo: dict[str, float]) -> dict[str, float]:
        """`combo` with each change the role may not make moved to the nearest level it may
        take (on a tie, the current decision, then the lower level)."""
        if self.permitted is None:
            return combo
        out = dict(combo)
        for a, v in combo.items():
            if self._permission(s, a, v):
                out[a] = min(
                    self._allowed_now(s, a), key=lambda x: (abs(x - v), x != s.target[a], x)
                )
        return out

    def _needs_approval(self, lever: str, value: float) -> Approval | None:
        x = self.approval_of.get(lever)
        if x is None or (x.above is None and x.below is None):
            return x
        if x.above is not None and value > x.above + 1e-9 * max(1.0, abs(x.above)):
            return x
        if x.below is not None and value < x.below - 1e-9 * max(1.0, abs(x.below)):
            return x
        return None

    def _request(self, s: EventState, t: int, lever: str, value: float, x: Approval) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        due = t + x.delay
        s.requests[lever] = (due, value)
        self._push(s, due, ANSWER, lever, value)
        entry = {"t": t, "kind": "requested", "name": lever, "value": _num(value)}
        s.log.append({**entry, "by": x.approver, "due": due})
        if due > t:  # the lever keeps its decision until the answer
            free, _ = s.locks.get(lever, (0, ""))
            if due > free:
                s.locks[lever] = (due, words["awaiting"].format(actor=x.approver))
            text = words["requested"].format(lever=lever, value=_num(value), actor=x.approver)
            self._notify(s, (lever,), text)

    def _observed(self, s: EventState, name: str, t: int) -> float:
        """`name` at period t (NaN before the episode window)."""
        return float(s.values[name][0, t]) if t >= 0 else float("nan")

    def _condition_holds(self, s: EventState, c: Condition, t: int) -> bool:
        x = self._observed(s, c.variable, t)
        if np.isnan(x):
            return False
        return x > c.threshold if c.above else x < c.threshold

    def _condition_text(self, c: Condition) -> str:
        words = WORDS.get(self.lang, WORDS["en"])
        stocks = getattr(self, "by_name", {})
        name = words["on_hand"].format(name=c.variable) if c.variable in stocks else c.variable
        return f"{name} {'>' if c.above else '<'} {_fmt(c.threshold)}"

    def _refusal(self, s: EventState, t: int, x: Approval, actor: Actor) -> tuple[str, str] | None:
        """(reason code, text) of a refusal at period t, None for an agreement."""
        words = WORDS.get(self.lang, WORDS["en"])
        if actor.quota is not None and s.granted.get(actor.name, 0) >= actor.quota:
            return "quota", words["why_quota"]
        for c in actor.refuse_if:
            if self._condition_holds(s, c, t - 1):  # the last observed period
                return "condition", self._condition_text(c)
        if actor.approve_rate < 1.0:
            u = 1.0 if s.draws is None else float(s.draws[self.approval_row[x.lever], t])
            if u >= actor.approve_rate:
                return "chance", ""
        return None

    def _answer(self, s: EventState, t: int, lever: str, value: float) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        x = self.approval_of[lever]
        actor = self.actors[x.approver]
        s.requests.pop(lever, None)
        refusal = self._refusal(s, t, x, actor)
        entry: dict[str, Any] = {"t": t, "name": lever, "value": _num(value), "by": actor.name}
        names = {"lever": lever, "value": _num(value), "actor": actor.name}
        if refusal is not None:
            s.log.append({**entry, "kind": "refused", "why": refusal[0]})
            text = words["refused"].format(**names)
            if refusal[1] and not actor.hidden:
                text += f" ({refusal[1]})"
            tail = f": {actor.refuse_message}" if actor.refuse_message else ""
            self._notify(s, (lever,), text + tail)
            return
        s.granted[actor.name] = s.granted.get(actor.name, 0) + 1
        if lever in self.momentary:  # placed this period; nothing more to decide on it
            due = t
            free, _ = s.locks.get(lever, (0, ""))
            if t + 1 > free:
                s.locks[lever] = (t + 1, words["approved_order"].format(actor=actor.name))
        else:
            s.target[lever] = value
            due = t + self._delay(lever)
        self._push(s, due, APPLY, lever, value)
        s.log.append({**entry, "kind": "approved", "due": due})
        text = words["approved"].format(**names)
        tail = f": {actor.approve_message}" if actor.approve_message else ""
        self._notify(s, (lever,), text + tail)

    def default_action(self, state: EnvState) -> int:
        """Change nothing: every lever keeps its last decision."""
        return self.action_index(_ev(state).target)

    def behaviour_action(self, state: EnvState) -> int:
        """The observed behaviour, made feasible. In replay mode a lever with a lead time
        is decided at the level the record shows when the change would arrive, so the
        applied levels follow the record; frozen levers keep their decision."""
        s = _ev(state)
        combo = dict(self.action_table[super().behaviour_action(s)])
        if self.mode == "replay":
            for a in self.actions:
                d = self._delay(a)
                if d:
                    v = float(s.values[a][0, min(s.t + d, s.stop - 1)])
                    if not np.isnan(v):
                        combo[a] = self._snap(a, v)
        combo.update(self._frozen(s))
        return self.action_index(self._feasible(s, combo))

    def _label(self, s: EventState, t: int) -> str:
        words = WORDS.get(self.lang, WORDS["en"])
        return words["end"] if t >= s.stop else str(self.panel.label(s.origin + t))

    def _reason(self, why: str) -> str:
        words = WORDS.get(self.lang, WORDS["en"])
        return words["irreversible"] if why == "irreversible" else why

    def why_illegal(self, state: EnvState, action: int) -> str:
        s = _ev(state)
        combo = self.action_table[action]
        for a, v in self._frozen(s).items():
            if combo[a] != v:
                free, why = s.locks[a]
                words = WORDS.get(self.lang, WORDS["en"])
                return words["frozen_now"].format(
                    lever=a, when=self._label(s, free), why=self._reason(why)
                )
        if self.permitted is not None:
            for a, v in combo.items():
                reason = self._permission(s, a, v)
                if reason:
                    return reason
        return ""

    def step(self, state: EnvState, action: int) -> float:
        s = _ev(state)
        if self.done(s):
            raise RuntimeError("episode finished")
        reason = self.why_illegal(s, action)
        if reason:
            raise ValueError(reason)
        t = s.t
        s.inbox, s.subjects = [], []
        for a, v in self.action_table[action].items():
            if v != s.target[a]:
                approval = self._needs_approval(a, v) if self.approval_of else None
                if approval is not None:
                    self._request(s, t, a, v, approval)
                    continue
                s.target[a] = v
                due = t + self._delay(a)
                self._push(s, due, APPLY, a, v)
                if a not in self.momentary:
                    entry = {"t": t, "kind": "decided", "name": a, "value": _num(v), "due": due}
                    s.log.append(entry)
        self._process(s, t)  # changes without lead time
        cost, s.cost_due = s.cost_due, 0.0
        reward = super().step(s, self.action_index(s.applied))
        for a in self.momentary:  # an order is placed once; keeping means not ordering again
            s.target[a] = s.applied[a] = self.defaults[a]
        self._check_rules(s, t)
        if self.done(s):
            cost += self._settle(s)
        else:
            self._process(s, s.t)  # what happens at the start of the next period
        s.total -= cost
        return reward - cost

    def _notify(self, s: EventState, about: tuple[str, ...], text: str) -> None:
        """A message for the next decision, about the variables, levers or systems `about`
        (an agent sees it if it sees one of them)."""
        s.inbox.append(text)
        s.subjects.append(about)

    @staticmethod
    def _about(rule: Rule) -> tuple[str, ...]:
        return (rule.variable, *rule.lock)

    def inbox(self, state: EnvState) -> list[str]:
        """The messages since the last decision that this view shows."""
        s = _ev(state)
        if self.visible is None:
            return list(s.inbox)
        return [
            m
            for m, about in zip(s.inbox, s.subjects, strict=True)
            if any(self.shows(x) for x in about)
        ]

    def _delay(self, lever: str) -> int:
        d = self.lever_dynamics.get(lever)
        return d.delay if d else 0

    def _push(self, s: EventState, due: int, kind: int, name: str, value: float) -> None:
        heapq.heappush(s.queue, (due, kind, s.seq, name, value))
        s.seq += 1

    def _process(self, s: EventState, t: int) -> None:
        while s.queue and s.queue[0][0] <= t:
            due, kind, _, name, value = heapq.heappop(s.queue)
            if kind == FIRE:
                self._fire(s, due, self.rules[name])
            elif kind == APPLY:
                self._apply(s, due, name, value)
            else:
                self._answer(s, due, name, value)

    def _holds(self, rule: Rule, s: EventState, t: int) -> bool:
        x = float(s.values[rule.variable][0, t])
        if np.isnan(x):
            return False
        return x > rule.threshold if rule.above else x < rule.threshold

    def _check_rules(self, s: EventState, t: int) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        for rule in self.dynamics.rules:
            if not self._holds(rule, s, t):
                s.armed[rule.name] = True
                continue
            if not s.armed[rule.name]:
                continue
            s.armed[rule.name] = False
            self._push(s, t + rule.delay, FIRE, rule.name, 0.0)
            s.log.append({"t": t, "kind": "scheduled", "name": rule.name, "due": t + rule.delay})
            if rule.announce:
                self._notify(
                    s, self._about(rule), words["warning"].format(name=rule.name, n=rule.delay)
                )

    def _fire(self, s: EventState, t: int, rule: Rule) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        if rule.cancel_if_cleared and not self._holds(rule, s, t - 1):
            s.log.append({"t": t, "kind": "cancelled", "name": rule.name})
            self._notify(s, self._about(rule), words["averted"].format(name=rule.name))
            return
        s.cost_due += rule.cost
        for lever in rule.lock:
            free, why = s.locks.get(lever, (0, ""))
            if t + rule.duration > free:
                s.locks[lever] = (t + rule.duration, f"{words['event']} {rule.name}")
        s.log.append({"t": t, "kind": "fired", "name": rule.name, "cost": rule.cost})
        text = f"{rule.name}" + (f": {rule.message}" if rule.message else "")
        if rule.cost:
            text += f" (-{_fmt(rule.cost)})"
        self._notify(s, self._about(rule), text)

    def _apply(self, s: EventState, t: int, lever: str, value: float) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        free, why = s.locks.get(lever, (0, ""))
        if why == "irreversible" and free > t and value != s.applied[lever]:
            s.log.append({"t": t, "kind": "blocked", "name": lever, "value": _num(value)})
            self._notify(s, (lever,), words["blocked"].format(lever=lever, value=_num(value)))
            return
        if value == s.applied[lever]:
            return
        s.applied[lever] = value
        d = self.lever_dynamics.get(lever)
        if lever not in self.momentary:
            s.log.append({"t": t, "kind": "applied", "name": lever, "value": _num(value)})
        if d is None:
            return
        s.cost_due += d.switch_cost
        if d.delay:
            self._notify(s, (lever,), words["applied"].format(lever=lever, value=_num(value)))
        if d.irreversible and value != self.defaults[lever]:
            until = s.stop if d.commit == 0 else t + d.commit
            if until > free:
                s.locks[lever] = (until, "irreversible")
            s.target[lever] = value
            kept = [e for e in s.queue if not (e[1] == APPLY and e[3] == lever)]
            for e in s.queue:
                if e not in kept:
                    s.log.append({"t": t, "kind": "blocked", "name": lever, "value": _num(e[4])})
            s.queue = kept
            heapq.heapify(s.queue)

    def _settle(self, s: EventState) -> float:
        """Consequences already triggered but due after the horizon, charged now."""
        total = 0.0
        last = s.t - 1
        for _due, kind, _, name, _ in sorted(s.queue):
            if kind != FIRE:
                continue
            rule = self.rules[name]
            if rule.cancel_if_cleared and not self._holds(rule, s, last):
                continue
            total += rule.cost
            s.log.append({"t": last, "kind": "charged_at_end", "name": name, "cost": rule.cost})
        for lever, (_due, value) in sorted(s.requests.items()):
            s.log.append({"t": last, "kind": "unanswered", "name": lever, "value": _num(value)})
        s.requests = {}
        s.queue = []
        return total

    def events(self, state: EnvState) -> list[dict[str, Any]]:
        """The episode's event log (decisions, applications, schedules, firings)."""
        return list(_ev(state).log)

    # -- look-ahead ------------------------------------------------------------------------
    def preview(
        self, state: EnvState, action: int, steps: int | None = None, samples: int = 8
    ) -> dict[str, Any]:
        """Projected return of `action` then "change nothing", over `steps` periods, on
        `samples` branches with fresh future noise. Uses one unit of the budget and charges
        `preview_cost` to the next reward.

        The branches redraw the noise of every equation from the current period on, with
        draws independent of the realized future; the same branches serve every action of a
        state (a paired comparison). Exogenous drivers keep their path in the episode (the
        calendar, and the weather as if forecast)."""
        s = _ev(state)
        budget = self.dynamics.preview_budget
        if s.previews >= budget:
            raise ValueError("no look-ahead simulation left in this episode")
        if self.done(s):
            raise RuntimeError("episode finished")
        if (steps is not None and steps < 1) or samples < 1:
            raise ValueError("steps and samples must be at least 1")
        reason = self.why_illegal(s, action)
        if reason:
            raise ValueError(reason)
        s.previews += 1
        horizon = steps if steps is not None else s.stop - s.t
        returns, fired = forecast(self, s, action, horizon, samples)
        s.cost_due += self.dynamics.preview_cost
        out = {
            "action": self.action_label(action),
            "steps": horizon,
            "samples": samples,
            "projected_return": float(np.mean(returns)),
            "projected_sd": float(np.std(returns)),
            "event_rate": fired,
            "previews_left": budget - s.previews,
        }
        s.log.append({"t": s.t, "kind": "preview", "name": out["action"]})
        return out

    # -- text interface --------------------------------------------------------------------
    def observe(self, state: EnvState) -> dict[str, Any]:
        s = _ev(state)
        obs = super().observe(s)
        obs["events"] = self.inbox(s)
        obs["in_flight"] = [
            {"lever": name, "value": _num(value), "effective": self._label(s, due)}
            for due, kind, _, name, value in sorted(s.queue)
            if kind == APPLY and self.shows(name)
        ]
        obs["frozen"] = {
            a: {"until": self._label(s, free), "reason": self._reason(why)}
            for a, (free, why) in sorted(s.locks.items())
            if free > s.t and self.shows(a)
        }
        if self.dynamics.preview_budget:
            obs["previews_left"] = self.dynamics.preview_budget - s.previews
        if self.governance.active:
            obs["governance"] = self._governance_view(s)
        return obs

    def _governance_view(self, s: EventState) -> dict[str, Any]:
        out: dict[str, Any] = {
            "role": None if self.role is None else self.role.name,
            "pending": [
                {
                    "lever": a,
                    "value": _num(v),
                    "approver": self.approval_of[a].approver,
                    "answer": self._label(s, due),
                }
                for a, (due, v) in sorted(s.requests.items())
                if self.shows(a)
            ],
        }
        left = {
            a.name: a.quota - s.granted.get(a.name, 0)
            for a in self.governance.actors
            if a.quota is not None and not a.hidden and self._shows_actor(a.name)
        }
        if left:
            out["approvals_left"] = left
        return out

    def _shows_actor(self, name: str) -> bool:
        """An actor is shown if it answers about a lever this view shows (or about none)."""
        if self.visible is None:
            return True
        levers = [x.lever for x in self.governance.approvals if x.approver == name]
        return not levers or any(self.shows(x) for x in levers)

    def _governance_lines(self, s: EventState) -> list[str]:
        words = WORDS.get(self.lang, WORDS["en"])
        g = self.governance
        head = words["governance"]
        notes: list[str] = []
        if self.role is not None and self.permitted is not None:
            head += f" ({words['role'].format(role=self.role.name)})"
            free, fixed = [], []
            for a in self.actions:
                if not self.shows(a):
                    continue
                levels = self.permitted[a]
                if not levels:
                    fixed.append(a)
                    continue
                parts = []
                if levels != self.levels[a]:
                    parts.append(", ".join(_fmt(v) for v in levels))
                if a in self.max_step:
                    parts.append(words["step"].format(step=_fmt(self.max_step[a])))
                free.append(a + (f" ({'; '.join(parts)})" if parts else ""))
            if free:
                notes.append("- " + words["may_change"].format(levers=", ".join(free)))
            if fixed:
                notes.append("- " + words["read_only"].format(levers=", ".join(fixed)))
        for x in g.approvals:
            if not self.shows(x.lever):
                continue
            bounds = []
            if x.above is not None:
                bounds.append(f"> {_fmt(x.above)}")
            if x.below is not None:
                bounds.append(f"< {_fmt(x.below)}")
            cond = " | ".join(bounds) if bounds else words["any_change"]
            text = words["approval"].format(lever=x.lever, cond=cond, actor=x.approver, n=x.delay)
            notes.append(f"- {text}")
        for actor in g.actors:
            if not self._shows_actor(actor.name):
                continue
            if actor.hidden:
                notes.append(f"- {actor.name}: {words['unknown']}")
                continue
            parts = [actor.description] if actor.description else []
            if actor.refuse_if:
                conds = " | ".join(self._condition_text(c) for c in actor.refuse_if)
                parts.append(words["refuses_if"].format(cond=conds))
            if actor.quota is not None:
                parts.append(words["quota"].format(n=actor.quota))
            if actor.approve_rate < 1.0:
                parts.append(words["rate"].format(p=round(100 * actor.approve_rate)))
            if parts:
                notes.append(f"- {actor.name}: {'; '.join(parts)}")
        lines = [f"{head}:", *notes]
        requests = {a: r for a, r in s.requests.items() if self.shows(a)}
        if requests:
            lines.append(f"{words['requests']}:")
            for a, (due, v) in sorted(requests.items()):
                item = words["pending_item"].format(
                    lever=a,
                    value=_num(v),
                    actor=self.approval_of[a].approver,
                    when=self._label(s, due),
                )
                lines.append(f"- {item}")
        return lines

    def _render_extra(self, state: EnvState) -> list[str]:
        s = _ev(state)
        words = WORDS.get(self.lang, WORDS["en"])
        lines: list[str] = []
        notes = []
        for d in self.dynamics.levers:
            if not self.shows(d.lever):
                continue
            parts = []
            if d.delay:
                parts.append(words["delay"].format(n=d.delay))
            if d.irreversible:
                parts.append(words["commit_n"].format(n=d.commit) if d.commit else words["commit"])
            if d.switch_cost:
                parts.append(words["switch"].format(c=_fmt(d.switch_cost)))
            if parts:
                notes.append(f"- {d.lever}: {', '.join(parts)}")
        for r in self.dynamics.rules:
            if r.hidden or not self.shows(r.variable):
                continue
            op = ">" if r.above else "<"
            head = words["rule"].format(
                variable=r.variable, op=op, threshold=_fmt(r.threshold), name=r.name, n=r.delay
            )
            parts = [head]
            if r.cost:
                parts.append(words["rule_cost"].format(c=_fmt(r.cost)))
            if r.lock:
                parts.append(words["rule_lock"].format(levers=", ".join(r.lock), n=r.duration))
            if r.cancel_if_cleared:
                parts.append(words["rule_cancel"])
            notes.append(f"- {', '.join(parts)}")
        if notes:
            lines += [f"{words['rules']}:", *notes]
        if self.governance.active:
            lines += self._governance_lines(s)
        inbox = self.inbox(s)
        if inbox:
            lines += [f"{words['events']}:", *(f"- {m}" for m in inbox)]
        flight = [
            f"- {name} → {json.dumps(_num(value))} ({words['effective']} {self._label(s, due)})"
            for due, kind, _, name, value in sorted(s.queue)
            if kind == APPLY and self.shows(name)
        ]
        if flight:
            lines += [f"{words['pending']}:", *flight]
        frozen = [
            f"- {a}: {self._reason(why)}, {words['until']} {self._label(s, free)}"
            for a, (free, why) in sorted(s.locks.items())
            if free > s.t and self.shows(a)
        ]
        if frozen:
            lines += [f"{words['frozen']}:", *frozen]
        if self.dynamics.preview_budget:
            left = self.dynamics.preview_budget - s.previews
            cost = self.dynamics.preview_cost
            tail = f" ({words['preview_cost']} {_fmt(cost)})" if cost else ""
            lines.append(f"{words['previews']}: {left}{tail}")
        return lines


# -- forecasts -------------------------------------------------------------------------------
FORECAST_SALT = 7


def redraw_future(env: TwinEnv, state: EnvState, rng: np.random.Generator) -> None:
    """Replace the noise of every equation from the current period on with fresh draws
    (in place). Pre-decision variables already realized this period stay as they are."""
    fresh = env._sample_noise(rng, state.stop)
    for name, column in fresh.items():
        if name in state.noise:
            state.noise[name][:, state.t :] = column[:, state.t :]
    if isinstance(state, EventState) and state.draws is not None:  # the actors' future answers
        draws = state.draws.copy()
        draws[:, state.t :] = rng.random((draws.shape[0], draws.shape[1] - state.t))
        state.draws = draws
    state.rng = rng


def branch_rng(state: EnvState, k: int) -> np.random.Generator:
    """Generator of forecast branch k at this state: a function of the episode seed and of
    the position, so every action of a state meets the same branches (paired comparisons),
    and independent of the realized future."""
    key = zlib.crc32(state.entity.encode())
    return np.random.default_rng([state.seed % 2**63, key, state.origin, state.t, k, FORECAST_SALT])


def forecast(
    env: TwinEnv, state: EnvState, action: int, horizon: int, samples: int
) -> tuple[list[float], dict[str, float]]:
    """Returns of `action` then "change nothing" over `horizon` periods on `samples` forecast
    branches (terminal value included), and the rate of each event in them. Costs already due
    at `state` are left out."""
    returns: list[float] = []
    counts: dict[str, int] = {}
    for k in range(samples):
        branch = env.clone(state)
        redraw_future(env, branch, branch_rng(state, k))
        if isinstance(branch, EventState):
            branch.cost_due = 0.0
        start = len(branch.log) if isinstance(branch, EventState) else 0
        total = env.step(branch, action)
        n = 1
        while not env.done(branch) and n < horizon:
            total += env.step(branch, env.default_action(branch))
            n += 1
        returns.append(total + env.terminal_value(branch))
        if isinstance(branch, EventState):
            for e in branch.log[start:]:
                if e["kind"] in ("fired", "charged_at_end"):
                    counts[e["name"]] = counts.get(e["name"], 0) + 1
    return returns, {k: v / samples for k, v in sorted(counts.items())}


def forecast_returns(env: TwinEnv, state: EnvState, horizon: int, samples: int) -> dict[int, float]:
    """Expected return of every legal action over `horizon` periods, estimated on forecast
    branches: what a planner that knows the twin but not the future noise can compute."""
    return {
        a: float(np.mean(forecast(env, state, a, horizon, samples)[0]))
        for a in env.legal_actions(state)
    }
