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
  Verifying before acting becomes a choice the agent learns.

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

import heapq
import json
import zlib
from dataclasses import dataclass, field, fields
from typing import Any

import numpy as np

from .env import EnvState, TwinEnv, _fmt, _num
from .spec import Rule

FIRE, APPLY = 0, 1  # order within a period: consequences first, then lever changes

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
    cost_due: float = 0.0  # charged to the next reward
    previews: int = 0

    def clone(self) -> EventState:
        base = super().clone()
        return EventState(
            **{f.name: getattr(base, f.name) for f in fields(EnvState)},
            applied=dict(self.applied),
            target=dict(self.target),
            queue=list(self.queue),
            seq=self.seq,
            locks=dict(self.locks),
            armed=dict(self.armed),
            log=[dict(x) for x in self.log],
            inbox=list(self.inbox),
            cost_due=self.cost_due,
            previews=self.previews,
        )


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
        return out

    # -- episode ---------------------------------------------------------------------------
    def reset(self, seed: int, entity: int | None = None, start: int | None = None) -> EventState:
        base = super().reset(seed, entity, start)
        state = EventState(**{f.name: getattr(base, f.name) for f in fields(EnvState)})
        state.applied = dict(self.defaults)
        state.target = dict(self.defaults)
        state.armed = dict.fromkeys(self.rules, True)
        return state

    def _frozen(self, s: EventState) -> dict[str, float]:
        return {a: s.target[a] for a, (free, _) in s.locks.items() if free > s.t}

    def legal_actions(self, state: EnvState) -> list[int]:
        s = _ev(state)
        frozen = self._frozen(s)
        return [
            i
            for i, combo in enumerate(self.action_table)
            if all(combo[a] == v for a, v in frozen.items())
        ]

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
        return self.action_index(combo)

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
        return ""

    def step(self, state: EnvState, action: int) -> float:
        s = _ev(state)
        if self.done(s):
            raise RuntimeError("episode finished")
        reason = self.why_illegal(s, action)
        if reason:
            raise ValueError(reason)
        t = s.t
        s.inbox = []
        for a, v in self.action_table[action].items():
            if v != s.target[a]:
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
            else:
                self._apply(s, due, name, value)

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
                s.inbox.append(words["warning"].format(name=rule.name, n=rule.delay))

    def _fire(self, s: EventState, t: int, rule: Rule) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        if rule.cancel_if_cleared and not self._holds(rule, s, t - 1):
            s.log.append({"t": t, "kind": "cancelled", "name": rule.name})
            s.inbox.append(words["averted"].format(name=rule.name))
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
        s.inbox.append(text)

    def _apply(self, s: EventState, t: int, lever: str, value: float) -> None:
        words = WORDS.get(self.lang, WORDS["en"])
        free, why = s.locks.get(lever, (0, ""))
        if why == "irreversible" and free > t and value != s.applied[lever]:
            s.log.append({"t": t, "kind": "blocked", "name": lever, "value": _num(value)})
            s.inbox.append(words["blocked"].format(lever=lever, value=_num(value)))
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
            s.inbox.append(words["applied"].format(lever=lever, value=_num(value)))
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
        obs["events"] = list(s.inbox)
        obs["in_flight"] = [
            {"lever": name, "value": _num(value), "effective": self._label(s, due)}
            for due, kind, _, name, value in sorted(s.queue)
            if kind == APPLY
        ]
        obs["frozen"] = {
            a: {"until": self._label(s, free), "reason": self._reason(why)}
            for a, (free, why) in sorted(s.locks.items())
            if free > s.t
        }
        if self.dynamics.preview_budget:
            obs["previews_left"] = self.dynamics.preview_budget - s.previews
        return obs

    def _render_extra(self, state: EnvState) -> list[str]:
        s = _ev(state)
        words = WORDS.get(self.lang, WORDS["en"])
        lines: list[str] = []
        notes = []
        for d in self.dynamics.levers:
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
            if r.hidden:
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
        if s.inbox:
            lines += [f"{words['events']}:", *(f"- {m}" for m in s.inbox)]
        flight = [
            f"- {name} → {json.dumps(_num(value))} ({words['effective']} {self._label(s, due)})"
            for due, kind, _, name, value in sorted(s.queue)
            if kind == APPLY
        ]
        if flight:
            lines += [f"{words['pending']}:", *flight]
        frozen = [
            f"- {a}: {self._reason(why)}, {words['until']} {self._label(s, free)}"
            for a, (free, why) in sorted(s.locks.items())
            if free > s.t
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
