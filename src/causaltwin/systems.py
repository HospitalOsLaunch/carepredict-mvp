"""Simulated enterprise systems sharing the twin's state: ERP, CRM, stock, ledger.

The twin answers "what does the market do?" (demand, churn...). The systems layer answers
"what does the enterprise do with it?", in software an agent operates (spec section
`systems`, see `spec.System`):

- `levers` systems own causal levers: a price list in an ERP, campaigns in a CRM. A decision
  goes through the system that owns the lever and reaches the twin with the event layer's
  lead times and commitments;
- an `inventory` system holds a stock consumed by an outcome. Sales are what the stock
  allows: min(demand, on hand); the rest is lost. Orders are an operational lever (decided
  each period, never a variable of the twin) that arrive after `lead_time`, up to
  `capacity`; orders and stock on hand cost. A stock-out freezes levers of other systems
  (no campaign while the shelves are empty) and is reported to the agent;
- a `ledger` system keeps the accounts of every period: the objective on sales, action costs,
  orders, holding, the objective lost to stock-outs, events, net.

State propagates across systems through the shared state and the event queue: a CRM
campaign raises the twin's demand, the demand empties the stock, the stock-out freezes the
CRM and shows in the ledger as lost objective. The twin itself is unchanged: demand stays the
market's demand (its lagged effects included); only what the enterprise sells and books
depends on the systems. Clones copy the systems with the rest, so counterfactual returns,
the look-ahead and every export work as before.

Agents act either with one decision per period (all levers at once, as elsewhere) or with
per-system tools within a period (`system_tools`, `ToolSession`): read a system, stage
decisions in the system that owns them, then end the period.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field, fields
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from .dynamics import APPLY, EventState, EventTwinEnv
from .env import EnvState, _fmt, _num, finite
from .spec import System

WORDS = {
    "en": {
        "systems": "Systems",
        "applied": "{lever} in force {value}",
        "decided": "decided {value} (effective at period {when})",
        "frozen": "frozen",
        "on_hand": "{n} on hand",
        "capacity": "capacity {n}",
        "transit": "in transit: {items}",
        "arrives": "{n} arriving at period {when}",
        "last": "last period: demand {demand}, sales {sales}, lost {lost}",
        "terms": "order among {levels}, lead time {n}",
        "order_cost": "{c} per order",
        "unit_cost": "{c} per unit",
        "holding": "holding {c} per unit and period",
        "ledger": (
            "last period: objective on sales {objective}, action costs {actions}, orders "
            "{orders}, holding {holding}, events {events}, net {net} (objective lost to "
            "stock-outs {lost}); total {total}"
        ),
        "objective": (
            " The objective counts what is sold (demand capped by the stock on hand); orders "
            "and holding are charged as they occur, unsold stock is valued at unit cost at the "
            "end. An order left out is not placed."
        ),
        "no_entry": "no period booked yet",
        "stockout": "stock-out",
        "stockout_msg": "stock-out in {name}: {lost} units of demand lost",
        "overflow": "{name}: {n} units refused, capacity reached",
        "order_desc": (
            "units ordered in {system} (stock consumed by {consumes}), arriving after {n} period(s)"
        ),
        "view": "Read the state of {name}",
        "set": "Stage new levels in {name} (applied when the period ends)",
        "order": "Stage an order in {name} (placed when the period ends)",
        "end": "End the period: apply the staged decisions, others keep their level",
    },
    "fr": {
        "systems": "Systèmes",
        "applied": "{lever} en vigueur {value}",
        "decided": "décidé {value} (effectif à la période {when})",
        "frozen": "gelé",
        "on_hand": "{n} en stock",
        "capacity": "capacité {n}",
        "transit": "en transit : {items}",
        "arrives": "{n} arrivant à la période {when}",
        "last": "période précédente : demande {demand}, ventes {sales}, perdues {lost}",
        "terms": "commande parmi {levels}, délai {n}",
        "order_cost": "{c} par commande",
        "unit_cost": "{c} par unité",
        "holding": "stockage {c} par unité et période",
        "ledger": (
            "période précédente : objectif sur les ventes {objective}, coûts d'actions "
            "{actions}, commandes {orders}, stockage {holding}, événements {events}, net {net} "
            "(objectif perdu en rupture {lost}) ; total {total}"
        ),
        "objective": (
            " L'objectif porte sur les ventes (la demande plafonnée par le stock disponible) ; "
            "commandes et stockage sont des charges au fil de l'eau, le stock invendu se "
            "valorise au coût unitaire en fin d'épisode. Une commande omise n'a pas lieu."
        ),
        "no_entry": "aucune période comptabilisée",
        "stockout": "rupture de stock",
        "stockout_msg": "rupture de stock dans {name} : {lost} unités de demande perdues",
        "overflow": "{name} : {n} unités refusées, capacité atteinte",
        "order_desc": (
            "unités commandées dans {system} (stock consommé par {consumes}), livrées après "
            "{n} période(s)"
        ),
        "view": "Lire l'état de {name}",
        "set": "Préparer de nouveaux niveaux dans {name} (appliqués à la fin de la période)",
        "order": "Préparer une commande dans {name} (passée à la fin de la période)",
        "end": "Terminer la période : appliquer les décisions préparées, les autres restent",
    },
}


@dataclass
class SystemsState(EventState):
    stock: dict[str, float] = field(default_factory=dict)  # on hand, per inventory system
    transit: list[tuple[int, str, float]] = field(default_factory=list)  # (due, system, qty)
    arrived: dict[str, float] = field(default_factory=dict)  # received this period
    flows: dict[str, dict[str, float]] = field(default_factory=dict)  # last period, per stock
    ledger: list[dict[str, Any]] = field(default_factory=list)

    def clone(self) -> Self:
        out = super().clone()
        out.stock = dict(self.stock)
        out.transit = list(self.transit)
        out.arrived = dict(self.arrived)
        out.flows = {k: dict(v) for k, v in self.flows.items()}
        out.ledger = [dict(x) for x in self.ledger]
        return out


def _neg(cost: float) -> str:
    """A charge as a signed amount, without "-0"."""
    return _fmt(-cost) if abs(cost) > 1e-9 else "0"


def _sys(state: EnvState) -> SystemsState:
    if not isinstance(state, SystemsState):
        raise TypeError("this environment needs a state from its own reset()")
    return state


class SystemsEnv(EventTwinEnv):
    """`EventTwinEnv` with the spec's systems (see the module docstring)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.systems = self.spec.systems
        self.by_name = {x.name: x for x in self.systems}
        self.stocks = [x for x in self.systems if x.type == "inventory"]
        self.owner = {
            lever: x.name for x in self.systems if x.type == "levers" for lever in x.levers
        }
        self.order_of = {x.order: x for x in self.stocks}
        # reference replenishment (no orders in the data): order up to 1.2 x the mean demand
        # over the lead time and the period
        self.base_stock: dict[str, float] = {}
        for x in self.stocks:
            column = self.panel.values.get(x.consumes)
            mean = float(np.nanmean(column)) if column is not None else 0.0
            self.base_stock[x.name] = max(mean, 0.0) * (x.lead_time + 1) * 1.2

    def _operational_levers(self) -> dict[str, tuple[tuple[float, ...], float]]:
        return {
            x.order: (tuple(sorted(set(x.order_levels))), 0.0)
            for x in self.spec.systems
            if x.type == "inventory"
        }

    def _words(self) -> dict[str, str]:
        return WORDS.get(self.lang, WORDS["en"])

    def lever_description(self, action: str) -> str:
        x = self.order_of.get(action)
        if x is not None:
            return self._words()["order_desc"].format(
                system=x.name, consumes=x.consumes, n=x.lead_time
            )
        owner = self.owner.get(action)
        text = super().lever_description(action)
        return f"{text} [{owner}]" if owner else text

    def objective_text(self, lang: str | None = None) -> str:
        words = WORDS.get(lang or self.lang, WORDS["en"])
        return super().objective_text(lang) + words["objective"]

    def info(self) -> dict[str, Any]:
        out = super().info()
        out["systems"] = [{"name": x.name, "type": x.type} for x in self.systems]
        return out

    # -- episode -------------------------------------------------------------------------------
    def reset(self, seed: int, entity: int | None = None, start: int | None = None) -> SystemsState:
        base = super().reset(seed, entity, start)
        state = SystemsState(**{f.name: getattr(base, f.name) for f in fields(EventState)})
        state.stock = {x.name: x.initial for x in self.stocks}
        state.flows = {x.name: {} for x in self.stocks}
        return state

    def behaviour_action(self, state: EnvState) -> int:
        """The observed behaviour on the causal levers; orders follow the reference
        replenishment rule (order up to the base stock), not observed data."""
        s = _sys(state)
        combo = dict(self.action_table[super().behaviour_action(s)])
        for x in self.stocks:
            position = s.stock[x.name] + sum(q for _, n, q in s.transit if n == x.name)
            need = self.base_stock[x.name] - position
            levels = self.levels[x.order]
            pick = 0.0
            if need > 0:
                enough = [v for v in levels if v >= need]
                pick = min(enough) if enough else max(levels)
            combo[x.order] = pick
        combo.update(self._frozen(s))  # an order agreed this period is already placed
        return self.action_index(self._feasible(s, combo))

    def _observed(self, s: EventState, name: str, t: int) -> float:
        """A stock's name reads its units on hand (governance conditions)."""
        x = self.by_name.get(name)
        if x is not None and x.type == "inventory":
            return _sys(s).stock[name]
        return super()._observed(s, name, t)

    def step(self, state: EnvState, action: int) -> float:
        s = _sys(state)
        reward = super().step(s, action)
        entry = s.ledger[-1]
        entry["events"] = entry["net"] - reward  # rule and look-ahead costs, settled events
        if self.done(s):
            extra = self._salvage(s)
            entry["salvage"] = extra
            reward += extra
            s.total += extra
        else:
            self._arrive(s, s.t)  # deliveries due at the start of the next period
        entry["net"] = reward
        return reward

    def _step_reward(
        self,
        state: EnvState,
        t: int,
        levels: Mapping[str, float],
        expected: Mapping[str, NDArray[np.float64]],
    ) -> float:
        s = _sys(state)
        sold: dict[str, float] = {}
        orders = holding = 0.0
        for x in self.stocks:
            qty = float(levels.get(x.order, 0.0))
            received = s.arrived.get(x.name, 0.0)
            if qty > 0:
                orders += x.order_cost + x.unit_cost * qty
                due = t + x.lead_time
                s.log.append(
                    {"t": t, "kind": "ordered", "name": x.name, "value": _num(qty), "due": due}
                )
                if x.lead_time == 0:
                    received += self._receive(s, x, qty, t)
                else:
                    s.transit.append((due, x.name, qty))
            demand = max(finite(s.values[x.consumes][0, t]), 0.0)
            on_hand = s.stock[x.name]
            sales = min(demand, on_hand)
            lost = demand - sales
            s.stock[x.name] = on_hand - sales
            sold[x.consumes] = sales
            holding += x.holding_cost * s.stock[x.name]
            s.flows[x.name] = {
                "demand": demand,
                "sales": sales,
                "lost": lost,
                "ordered": qty,
                "received": received,
                "on_hand": s.stock[x.name],
            }
            if lost > 1e-9:
                self._stockout(s, x, t, lost)
        s.arrived = {}
        on_sales = self.objective(s.values, t, expected, sold)
        with_actions = self.charge(on_sales, levels)
        unconstrained = self.objective(s.values, t, expected)
        net = with_actions - orders - holding
        s.ledger.append(
            {
                "t": t,
                "period": str(self.panel.label(s.origin + t)),
                "objective": on_sales,
                "action_costs": on_sales - with_actions,
                "orders": orders,
                "holding": holding,
                "lost_objective": unconstrained - on_sales,
                "events": 0.0,
                "net": net,
            }
        )
        return net

    def _receive(self, s: SystemsState, x: System, qty: float, t: int) -> float:
        room = float("inf") if x.capacity is None else max(x.capacity - s.stock[x.name], 0.0)
        kept = min(qty, room)
        s.stock[x.name] += kept
        s.log.append({"t": t, "kind": "received", "name": x.name, "value": _num(kept)})
        if qty - kept > 1e-9:
            s.log.append({"t": t, "kind": "overflow", "name": x.name, "value": _num(qty - kept)})
            text = self._words()["overflow"].format(name=x.name, n=_fmt(qty - kept))
            self._notify(s, (x.name, x.order), text)
        return kept

    def _arrive(self, s: SystemsState, t: int) -> None:
        keep: list[tuple[int, str, float]] = []
        for due, name, qty in s.transit:
            if due <= t:
                got = self._receive(s, self.by_name[name], qty, t)
                s.arrived[name] = s.arrived.get(name, 0.0) + got
            else:
                keep.append((due, name, qty))
        s.transit = keep

    def _stockout(self, s: SystemsState, x: System, t: int, lost: float) -> None:
        words = self._words()
        s.log.append({"t": t, "kind": "stockout", "name": x.name, "lost": round(lost, 6)})
        for lever in x.stockout_lock:
            free, _ = s.locks.get(lever, (0, ""))
            until = t + 1 + x.stockout_duration
            if until > free:
                s.locks[lever] = (until, f"{words['stockout']} {x.name}")
        text = words["stockout_msg"].format(name=x.name, lost=_fmt(lost))
        tail = f" ({x.stockout_message})" if x.stockout_message else ""
        self._notify(s, (x.name, x.order, *x.stockout_lock), text + tail)

    def _salvage(self, s: SystemsState) -> float:
        """Stock on hand and in transit valued at unit cost (systems with `salvage`)."""
        total = 0.0
        for x in self.stocks:
            if x.salvage and x.unit_cost:
                units = s.stock[x.name] + sum(q for _, n, q in s.transit if n == x.name)
                total += x.unit_cost * units
        return total

    def terminal_value(self, state: EnvState) -> float:
        """A truncated window (look-ahead, counterfactual returns) values the stock it leaves
        as the end of the episode does; at the end the salvage is already in the reward.
        Without it, a short window counts what an order costs, not what it buys."""
        s = _sys(state)
        return 0.0 if self.done(s) else self._salvage(s)

    # -- views ---------------------------------------------------------------------------------
    def system_view(self, state: EnvState, system: System) -> dict[str, Any]:
        """What the system shows: machine-readable, the same information as the text."""
        s = _sys(state)
        if system.type == "levers":
            frozen = self._frozen(s)
            levers = {}
            for lever in system.levers:
                flight = [
                    {"value": _num(v), "effective": self._label(s, due)}
                    for due, kind, _, name, v in sorted(s.queue)
                    if kind == APPLY and name == lever
                ]
                levers[lever] = {
                    "in_force": _num(s.applied[lever]),
                    "decided": _num(s.target[lever]),
                    "in_flight": flight,
                    "frozen_until": self._label(s, s.locks[lever][0]) if lever in frozen else None,
                    "levels": [_num(v) for v in self.levels[lever]],
                }
                levers[lever].update(self._lever_governance(s, lever))
            return {"type": "levers", "description": system.description, "levers": levers}
        if system.type == "inventory":
            return {
                "type": "inventory",
                "description": system.description,
                "consumes": system.consumes,
                "on_hand": _num(s.stock[system.name]),
                "capacity": None if system.capacity is None else _num(system.capacity),
                "in_transit": [
                    {"quantity": _num(q), "arrives": self._label(s, due)}
                    for due, n, q in sorted(s.transit)
                    if n == system.name
                ],
                "last_period": {k: _num(v) for k, v in s.flows[system.name].items()},
                "order_lever": system.order,
                "order_levels": [_num(v) for v in self.levels[system.order]],
                "lead_time": system.lead_time,
                **self._lever_governance(s, system.order),
            }
        last = s.ledger[-1] if s.ledger else None
        return {
            "type": "ledger",
            "description": system.description,
            "last_period": None
            if last is None
            else {k: (_num(v) if isinstance(v, float) else v) for k, v in last.items()},
            "total": _num(s.total),
            "periods": len(s.ledger),
        }

    def _lever_governance(self, s: SystemsState, lever: str) -> dict[str, Any]:
        """Permitted levels and pending request of a lever (only with governance)."""
        out: dict[str, Any] = {}
        if self.permitted is not None:
            out["permitted"] = [_num(v) for v in self.permitted[lever]]
        if lever in self.approval_of:
            pending = s.requests.get(lever)
            out["awaiting_approval"] = (
                None
                if pending is None
                else {
                    "value": _num(pending[1]),
                    "approver": self.approval_of[lever].approver,
                    "answer": self._label(s, pending[0]),
                }
            )
        return out

    def observe(self, state: EnvState) -> dict[str, Any]:
        s = _sys(state)
        obs = super().observe(s)
        obs["systems"] = {
            x.name: self.system_view(s, x) for x in self.systems if self.shows(x.name)
        }
        return obs

    def _render_extra(self, state: EnvState) -> list[str]:
        s = _sys(state)
        words = self._words()
        lines = super()._render_extra(s)
        out = [f"{words['systems']}:"]
        for x in self.systems:
            if not self.shows(x.name):
                continue
            head = f"- {x.name}" + (f" ({x.description})" if x.description else "") + ": "
            view = self.system_view(s, x)
            if x.type == "levers":
                parts = []
                for lever, v in view["levers"].items():
                    text = words["applied"].format(lever=lever, value=v["in_force"])
                    for f in v["in_flight"]:
                        text += ", " + words["decided"].format(
                            value=f["value"], when=f["effective"]
                        )
                    if v["frozen_until"]:
                        text += f" ({words['frozen']})"
                    parts.append(text)
                out.append(head + "; ".join(parts))
            elif x.type == "inventory":
                parts = [words["on_hand"].format(n=_fmt(s.stock[x.name]))]
                if x.capacity is not None:
                    parts[0] += f" ({words['capacity'].format(n=_fmt(x.capacity))})"
                if view["in_transit"]:
                    items = ", ".join(
                        words["arrives"].format(n=_fmt(float(i["quantity"])), when=i["arrives"])
                        for i in view["in_transit"]
                    )
                    parts.append(words["transit"].format(items=items))
                f = s.flows[x.name]
                if f:
                    parts.append(
                        words["last"].format(
                            demand=_fmt(f["demand"]), sales=_fmt(f["sales"]), lost=_fmt(f["lost"])
                        )
                    )
                levels = ", ".join(_fmt(v) for v in self.levels[x.order])
                terms = [words["terms"].format(levels=levels, n=x.lead_time)]
                if x.order_cost:
                    terms.append(words["order_cost"].format(c=_fmt(x.order_cost)))
                if x.unit_cost:
                    terms.append(words["unit_cost"].format(c=_fmt(x.unit_cost)))
                if x.holding_cost:
                    terms.append(words["holding"].format(c=_fmt(x.holding_cost)))
                parts.append(f"{x.order}: " + ", ".join(terms))
                out.append(head + "; ".join(parts))
            else:
                last = s.ledger[-1] if s.ledger else None
                if last is None:
                    out.append(head + words["no_entry"])
                    continue
                out.append(
                    head
                    + words["ledger"].format(
                        objective=_fmt(last["objective"]),
                        actions=_neg(last["action_costs"]),
                        orders=_neg(last["orders"]),
                        holding=_neg(last["holding"]),
                        events=_neg(last["events"]),
                        net=_fmt(last["net"]),
                        lost=_neg(last["lost_objective"]),
                        total=_fmt(s.total),
                    )
                )
        return [*lines, *out]


# -- per-system tools ------------------------------------------------------------------------------
END_PERIOD = "end_period"


def _function(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "additionalProperties": False,
            },
        },
    }


def system_tools(env: SystemsEnv) -> list[dict[str, Any]]:
    """Function-calling schemas: `<system>_view` for every system, `<system>_set` for the
    levers a system owns, `<system>_order` for a stock, and `end_period`. With a role, only
    the levers it may change appear, with the levels it may choose."""
    words = env._words()

    def levels(lever: str) -> tuple[float, ...]:
        return env.levels[lever] if env.permitted is None else env.permitted[lever]

    tools = []
    for x in env.systems:
        tools.append(_function(f"{x.name}_view", words["view"].format(name=x.name), {}))
        if x.type == "levers":
            properties = {
                lever: {
                    "type": "number",
                    "enum": [_num(v) for v in levels(lever)],
                    "description": env.lever_description(lever),
                }
                for lever in x.levers
                if levels(lever)
            }
            if properties:
                description = words["set"].format(name=x.name)
                tools.append(_function(f"{x.name}_set", description, properties))
        elif x.type == "inventory" and levels(x.order):
            choices = sorted({*levels(x.order), env.defaults[x.order]})  # 0: no order
            quantity = {
                "type": "number",
                "enum": [_num(v) for v in choices],
                "description": env.lever_description(x.order),
            }
            tools.append(
                _function(
                    f"{x.name}_order", words["order"].format(name=x.name), {"quantity": quantity}
                )
            )
    tools.append(_function(END_PERIOD, words["end"], {}))
    return tools


class ToolSession:
    """Tool calls within periods: reads, decisions staged in the system that owns them, then
    `end_period` applies them (levers not staged keep their decision, no order is placed)."""

    def __init__(
        self, env: SystemsEnv, state: EnvState, staged: MutableMapping[str, float] | None = None
    ) -> None:
        self.env, self.state = env, state
        self.staged: MutableMapping[str, float] = {} if staged is None else staged

    def _level(self, lever: str, value: Any) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{lever}: a number is expected") from exc
        if v not in self.env.levels[lever]:
            allowed = [_num(x) for x in self.env.levels[lever]]
            raise ValueError(f"{lever}: {_num(v)} is not one of {allowed}")
        return v

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if arguments is not None and not isinstance(arguments, Mapping):
            raise ValueError("arguments must be an object")
        env, s, args = self.env, self.state, dict(arguments or {})
        if env.done(s):
            raise RuntimeError("episode finished")
        if name == END_PERIOD:
            action = env.action_index(dict(self.staged), env.keep_levels(s))
            reason = env.why_illegal(s, action)
            if reason:
                raise ValueError(reason)
            reward = env.step(s, action)
            self.staged.clear()
            done = env.done(s)
            return {
                "action": env.action_label(action),
                "reward": reward,
                "done": done,
                "events": [] if done else env.observe(s)["events"],
                "text": None if done else env.render(s),
            }
        system_name, _, verb = name.rpartition("_")
        x = env.by_name.get(system_name)
        if x is None or verb not in ("view", "set", "order"):
            raise ValueError(f"unknown tool {name!r}")
        if verb == "view":
            return env.system_view(s, x)
        if verb == "set" and x.type == "levers":
            unknown = set(args) - set(x.levers)
            if unknown:
                raise ValueError(f"{x.name} does not own {sorted(unknown)}")
            for lever, value in args.items():
                v = self._level(lever, value)
                reason = env.why_illegal(s, env.action_index({lever: v}, env.keep_levels(s)))
                if reason:
                    raise ValueError(reason)
                self.staged[lever] = v
            return {"staged": dict(self.staged)}
        if verb == "order" and x.type == "inventory":
            v = self._level(x.order, args.get("quantity", 0))
            reason = env.why_illegal(s, env.action_index({x.order: v}, env.keep_levels(s)))
            if reason:
                raise ValueError(reason)
            self.staged[x.order] = v
            return {"staged": dict(self.staged)}
        raise ValueError(f"{x.name} has no tool {verb!r}")
