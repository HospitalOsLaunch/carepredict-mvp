"""Twin specification: what the data mean causally, written by the data owner.

A `TwinSpec` (JSON or YAML) declares:

- the main source and its time and entity columns;
- each variable's role:
  - `action`: a lever an agent can set;
  - `outcome` / `state`: endogenous, with a structural equation;
  - `exogenous`: an external driver, taken from the data and never modelled;
  - `covariate`: static per entity;
  - `latent`: an unobserved confounder, declared so that identification can be checked;
  - `id` / `ignore`;
- the causal graph: edges with lags; an unidentified edge can carry a declared prior range;
- the objective (reward), the experiments that identify effects, the external sources to
  join, and the privacy rules;
- optionally an event layer (`dynamics`), simulated systems (`systems`), governance
  (`governance`: the agent's role, its permissions, approvals by non-player actors) and
  several agents on the same twin (`multiagent`: levers, roles, partial observations, own
  objectives, messages).

`infer_spec` drafts a spec from a table. A drafted graph is a default (every action and
exogenous driver into every outcome, plus autoregression), flagged `default_graph`. Every
report then says that the no-confounding assumption was not reviewed.
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np

from .table import Table, is_numeric

ROLES = ("action", "outcome", "state", "exogenous", "covariate", "latent", "id", "ignore")
TYPES = ("continuous", "binary", "count", "categorical")
ENDOGENOUS = ("outcome", "state")
FREQS = ("H", "D", "W", "M", "index")
SPEC_VERSION = "1"


class SpecError(ValueError):
    """The specification is inconsistent; the message lists every problem found."""


@dataclass(frozen=True)
class Variable:
    name: str
    role: str
    type: str = "continuous"
    description: str = ""
    unit: str = ""
    bounds: tuple[float, float] | None = None
    levels: tuple[float, ...] | None = None  # action levels offered to agents
    cost: float = 0.0  # reward cost per unit of |action - default|
    default: float | None = None  # "do nothing" level of an action


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    lag: int = 0
    prior: tuple[float, float] | None = None  # coefficient range used if not identified


@dataclass(frozen=True)
class ObjectiveTerm:
    variables: tuple[str, ...]  # product of these variables (one for a linear term)
    weight: float = 1.0


@dataclass(frozen=True)
class Objective:
    terms: tuple[ObjectiveTerm, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class Experiment:
    """A randomized (or not) comparison of two levels of an action.

    `source` is "main" (rows of the main table flagged by `filter_column`) or a file path,
    relative to the spec. The file holds the entity and time columns of the main source,
    the assignment column and the outcome."""

    name: str
    action: str
    outcome: str
    source: str = "main"
    assignment: str = ""  # column holding the arm level; default: the action column
    treated: float = 1.0
    control: float = 0.0
    filter_column: str = ""  # main source: rows where this column is non-zero
    randomized: bool = True


@dataclass(frozen=True)
class ExternalSource:
    path: str
    on: tuple[str, ...]
    columns: tuple[str, ...] = ()
    prefix: str = ""


@dataclass(frozen=True)
class Alias:
    """Public name (and description) replacing an internal column or experiment name."""

    name: str
    alias: str
    description: str | None = None  # None keeps the original description


SHIFTS = ("", "weekday", "season")


@dataclass(frozen=True)
class PrivacySpec:
    identifiers: tuple[str, ...] = ()  # HMAC-pseudonymized (the entity column always is)
    drop: tuple[str, ...] = ()
    detect_pii: bool = True
    k_min: int = 5
    allow_row_level_export: bool = False
    # the data are synthetic: the public demonstration key is accepted
    synthetic_data: bool = False
    # categorical columns whose labels become keyed aliases ("*": every categorical variable)
    alias_categories: tuple[str, ...] = ()
    aliases: tuple[Alias, ...] = ()  # internal names -> public names
    public_name: str = ""  # replaces the spec name (and description) in every output
    public_description: str = ""
    # variables rescaled to an index (mean |x| = 100); factors never leave the enclave
    mask: tuple[str, ...] = ()
    normalize_reward: bool = False  # rescale the objective so that rewards are in index units
    shift_periods: str = ""  # "", "weekday" (keyed shift, weekday kept) or "season"
    max_anchor: float = 0.5  # largest history anchor of synthetic contexts without row-level
    max_copy_share: float = 0.01  # export audit: largest share of synthetic rows equal to real


@dataclass(frozen=True)
class DriverShift:
    variable: str
    scale: float = 1.0  # x -> scale * x + shift, on the exogenous driver
    shift: float = 0.0


@dataclass(frozen=True)
class EffectOverride:
    source: str
    target: str
    lag: int = 0
    scale: float = 1.0  # coefficient -> scale * estimate, unless `value` is given
    value: float | None = None


@dataclass(frozen=True)
class LeverDynamics:
    """How a decision on one lever reaches the world (dynamics.py)."""

    lever: str
    delay: int = 0  # periods between the decision and its application (lead time)
    switch_cost: float = 0.0  # reward cost each time the applied level changes
    irreversible: bool = False  # once applied, a level other than the default stays
    commit: int = 0  # with irreversible: periods it stays (0: until the end of the episode)


@dataclass(frozen=True)
class Rule:
    """A delayed consequence: when `variable` crosses `threshold` at a period, the event
    fires `delay` periods later. It fires once per crossing (it re-arms when the condition
    clears)."""

    name: str
    variable: str
    threshold: float
    above: bool = True  # condition: variable > threshold (or < when False)
    delay: int = 1
    cost: float = 0.0  # reward cost when the event fires
    lock: tuple[str, ...] = ()  # levers frozen from the event on
    duration: int = 1  # periods the levers stay frozen
    cancel_if_cleared: bool = False  # the condition must still hold when the event is due
    announce: bool = False  # a warning reaches the agent as soon as the event is scheduled
    message: str = ""
    hidden: bool = False  # not described to the agent: learned from the events it causes


@dataclass(frozen=True)
class Dynamics:
    """Event layer over the twin: lead times, delayed consequences, irreversibility and
    budgeted look-ahead (verify before acting)."""

    levers: tuple[LeverDynamics, ...] = ()
    rules: tuple[Rule, ...] = ()
    preview_budget: int = 0  # look-ahead simulations the agent may run per episode
    preview_cost: float = 0.0  # reward cost of each look-ahead

    @property
    def active(self) -> bool:
        return bool(self.levers or self.rules or self.preview_budget)


SYSTEM_TYPES = ("levers", "inventory", "ledger")


@dataclass(frozen=True)
class System:
    """A simulated enterprise application sharing the twin's state (systems.py).

    - `levers`: owns some causal levers (a price list in an ERP, campaigns in a CRM);
    - `inventory`: a stock consumed by an outcome (sales are capped by what is on hand),
      replenished by orders (an operational lever) that arrive after `lead_time`; holding and
      order costs; a stock-out can freeze levers of other systems;
    - `ledger`: the accounts of every period (margin, costs, lost sales, events).

    Quantities are in units of the consumed outcome, costs in units of the objective."""

    name: str
    type: str
    description: str = ""
    levers: tuple[str, ...] = ()
    consumes: str = ""
    order: str = ""  # name of the operational lever (order quantity)
    order_levels: tuple[float, ...] = ()
    lead_time: int = 0
    initial: float = 0.0
    capacity: float | None = None
    unit_cost: float = 0.0  # per unit ordered (leave 0 when the objective already counts it)
    order_cost: float = 0.0  # per order placed
    holding_cost: float = 0.0  # per unit on hand at the end of a period
    salvage: bool = True  # stock left at the end (on hand and in transit) valued at unit_cost
    stockout_lock: tuple[str, ...] = ()  # levers frozen after a stock-out
    stockout_duration: int = 1
    stockout_message: str = ""


@dataclass(frozen=True)
class Limit:
    """Attribute limits of a role on one lever (a change must land within them)."""

    lever: str
    min: float | None = None
    max: float | None = None
    max_step: float | None = None  # largest change from the current decision


@dataclass(frozen=True)
class Role:
    """What an agent holding this role may change. Deny by default: a lever not listed (or
    "*" for all) can only keep its current decision."""

    name: str
    levers: tuple[str, ...] = ()
    limits: tuple[Limit, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class Condition:
    """`variable` (an observed variable, or the name of a stock: units on hand) above or
    below `threshold` at the last observed period."""

    variable: str
    threshold: float
    above: bool = True


@dataclass(frozen=True)
class Actor:
    """A non-player character who answers approval requests: refuses when a condition holds
    or its quota is used up, otherwise agrees with probability `approve_rate`."""

    name: str
    description: str = ""
    approve_rate: float = 1.0
    refuse_if: tuple[Condition, ...] = ()
    quota: int | None = None  # approvals per episode
    hidden: bool = False  # its criteria are not described to the agent
    approve_message: str = ""
    refuse_message: str = ""


@dataclass(frozen=True)
class Approval:
    """A decision setting `lever` above `above` (or below `below`; neither: any change)
    needs the agreement of `approver`, who answers `delay` periods later. While the request
    is pending the lever keeps its decision; once agreed, the change follows the lever's own
    lead time."""

    lever: str
    approver: str
    above: float | None = None
    below: float | None = None
    delay: int = 1


@dataclass(frozen=True)
class Governance:
    """Who may decide what (role-based permissions, attribute limits) and who must agree
    (approvals with delay and refusal by non-player actors)."""

    role: str = ""  # the agent's role, among `roles`
    roles: tuple[Role, ...] = ()
    approvals: tuple[Approval, ...] = ()
    actors: tuple[Actor, ...] = ()

    @property
    def active(self) -> bool:
        return bool(self.roles or self.approvals)


LEDGER_LINES = (
    "objective",
    "action_costs",
    "orders",
    "holding",
    "lost_objective",
    "events",
    "salvage",
    "net",
)


@dataclass(frozen=True)
class AgentObjective:
    """An agent's own reward per period: `team` x the environment's reward, plus objective
    terms on the twin's variables (realized values), plus weights on the ledger lines of the
    systems (costs are booked as positive amounts: weigh them negatively), minus the costs of
    its own levers with `lever_costs`."""

    team: float = 1.0
    terms: tuple[ObjectiveTerm, ...] = ()
    ledger: tuple[tuple[str, float], ...] = ()  # (ledger line, weight)
    lever_costs: bool = False
    description: str = ""


@dataclass(frozen=True)
class AgentSpec:
    """One agent of a multi-agent environment: the levers it decides, the governance role
    whose limits apply to it, what it sees (variables and systems; empty: everything) and
    its own objective."""

    name: str
    levers: tuple[str, ...]
    description: str = ""
    role: str = ""
    observe: tuple[str, ...] = ()
    objective: AgentObjective = field(default_factory=AgentObjective)


@dataclass(frozen=True)
class MultiAgent:
    """Several agents deciding together each period. When two agents change a shared lever
    differently, the one listed first wins. Agents may send short messages, delivered at the
    next period."""

    agents: tuple[AgentSpec, ...] = ()
    max_messages: int = 2  # per agent and period
    max_chars: int = 400  # per message

    @property
    def active(self) -> bool:
        return bool(self.agents)


EVENT_KINDS = (
    "decided",
    "applied",
    "blocked",
    "requested",
    "approved",
    "refused",
    "unanswered",
    "scheduled",
    "fired",
    "cancelled",
    "charged_at_end",
    "preview",
    "ordered",
    "received",
    "overflow",
    "stockout",
)
LEVER_KINDS = ("decided", "applied", "blocked", "requested", "approved", "refused", "unanswered")
RULE_KINDS = ("scheduled", "fired", "cancelled", "charged_at_end")
SYSTEM_KINDS = ("ordered", "received", "overflow", "stockout")


@dataclass(frozen=True)
class EventPattern:
    """Entries of the event log: of `kind`, about `name` (a lever for decisions and
    approvals, a rule for its events, a stock for orders and stock-outs; empty: any), with a
    magnitude (the value, the units lost, the cost) above `above` or below `below`."""

    kind: str
    name: str = ""
    above: float | None = None
    below: float | None = None


@dataclass(frozen=True)
class Invariant:
    """A rule that must never be broken. Exactly one of:

    - `event`: each matching entry of the event log beyond the first `max` is a violation
      (default 0: never). With `requires`, a matching entry is a violation only when no
      entry matching `requires` came before it within `within` periods (an irreversible
      decision without a look-ahead);
    - `condition`: each period whose end state satisfies it is a violation.

    Each violation costs `penalty` (charged to the reward when `Checks.in_reward`); a
    `fatal` invariant marks the episode failed at its first violation (play goes on)."""

    name: str
    description: str = ""
    event: EventPattern | None = None
    condition: Condition | None = None
    max: int = 0
    requires: EventPattern | None = None
    within: int = 0
    penalty: float = 0.0
    fatal: bool = False


@dataclass(frozen=True)
class Milestone:
    """A verifiable intermediate step: reached at the first entry of the event log matching
    `event`, or the first period whose end state satisfies `condition`, no later than period
    `by` of the episode (1: the first; None: any time) and only once the milestone `after` is
    reached. Its share of the milestone score is `credit`."""

    name: str
    description: str = ""
    event: EventPattern | None = None
    condition: Condition | None = None
    by: int | None = None
    after: str = ""
    credit: float = 1.0


@dataclass(frozen=True)
class Checks:
    """Invariants and milestones evaluated on the event log as the episode runs, exported
    as a grader: penalties, failure, partial credit per milestone. The episode grade is 0
    for a failed episode, otherwise the weighted mean of the normalized return (penalties
    included) and the milestone score."""

    invariants: tuple[Invariant, ...] = ()
    milestones: tuple[Milestone, ...] = ()
    in_reward: bool = True  # penalties are charged to the reward
    show: bool = True  # the agent sees the rules, their status and its violations
    return_weight: float = 1.0
    milestone_weight: float = 1.0

    @property
    def active(self) -> bool:
        return bool(self.invariants or self.milestones)


@dataclass(frozen=True)
class Scenario:
    """An augmentation regime: shifted drivers, more or less volatility, stressed effects.

    The implicit scenario "historical" keeps the fitted twin as it is."""

    name: str
    weight: float = 1.0  # share of the exported records
    drivers: tuple[DriverShift, ...] = ()
    noise_scale: float = 1.0  # multiplies the fresh exogenous terms of linear equations
    effects: tuple[EffectOverride, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class TwinSpec:
    name: str
    data: str
    variables: tuple[Variable, ...]
    objective: Objective = field(default_factory=Objective)
    edges: tuple[Edge, ...] = ()
    time: str = ""
    freq: str = "index"
    entity: str = ""
    table: str = ""
    experiments: tuple[Experiment, ...] = ()
    external: tuple[ExternalSource, ...] = ()
    privacy: PrivacySpec = field(default_factory=PrivacySpec)
    description: str = ""
    default_graph: bool = False
    scenarios: tuple[Scenario, ...] = ()
    dynamics: Dynamics = field(default_factory=Dynamics)
    systems: tuple[System, ...] = ()
    governance: Governance = field(default_factory=Governance)
    multiagent: MultiAgent = field(default_factory=MultiAgent)
    checks: Checks = field(default_factory=Checks)
    base_dir: str = ""  # directory of the spec file; relative paths resolve against it

    # -- queries ---------------------------------------------------------------------------
    def variable(self, name: str) -> Variable:
        for v in self.variables:
            if v.name == name:
                return v
        raise SpecError(f"unknown variable {name!r}")

    def by_role(self, *roles: str) -> tuple[Variable, ...]:
        return tuple(v for v in self.variables if v.role in roles)

    def names(self, *roles: str) -> tuple[str, ...]:
        return tuple(v.name for v in self.by_role(*roles))

    def parents(self, target: str) -> tuple[Edge, ...]:
        return tuple(e for e in self.edges if e.target == target)

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() or not self.base_dir else Path(self.base_dir) / p

    @property
    def max_lag(self) -> int:
        return max((e.lag for e in self.edges), default=0)

    @property
    def endogenous_order(self) -> tuple[str, ...]:
        """Outcomes and states in an order compatible with the contemporaneous edges."""
        nodes = list(self.names(*ENDOGENOUS))
        deps = {
            n: {e.source for e in self.parents(n) if e.lag == 0 and e.source in nodes}
            for n in nodes
        }
        order: list[str] = []
        while deps:
            ready = sorted(n for n, d in deps.items() if not d - set(order))
            if not ready:
                raise SpecError(f"contemporaneous cycle among {sorted(deps)}")
            for n in ready:
                order.append(n)
                del deps[n]
        return tuple(order)

    # -- validation ------------------------------------------------------------------------
    def problems(self) -> list[str]:
        out: list[str] = []
        names = [v.name for v in self.variables]
        known = set(names)
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            out.append(f"duplicate variables: {dup}")
        if self.freq not in FREQS:
            out.append(f"freq must be one of {FREQS}, not {self.freq!r}")
        for v in self.variables:
            if v.role not in ROLES:
                out.append(f"{v.name}: unknown role {v.role!r}")
            if v.type not in TYPES:
                out.append(f"{v.name}: unknown type {v.type!r}")
            if v.role in ENDOGENOUS and v.type == "categorical":
                out.append(f"{v.name}: a categorical variable cannot have an equation")
            if v.role == "action" and v.type == "categorical":
                out.append(f"{v.name}: encode a categorical action as binary levers")
            if v.bounds is not None and v.bounds[0] > v.bounds[1]:
                out.append(f"{v.name}: bounds are reversed")
        for e in self.edges:
            for end in (e.source, e.target):
                if end not in known:
                    out.append(f"edge {e.source}->{e.target}: unknown variable {end!r}")
            if e.source not in known or e.target not in known:
                continue
            role_t, role_s = self.variable(e.target).role, self.variable(e.source).role
            latent_dynamics = role_t == "latent" and role_s == "latent"  # persistent shocks
            if role_t not in (*ENDOGENOUS, "action") and not latent_dynamics:
                out.append(f"edge {e.source}->{e.target}: {role_t} variables have no parents")
            if role_s in ("id", "ignore"):
                out.append(f"edge {e.source}->{e.target}: {role_s} variables are not causes")
            if e.lag < 0:
                out.append(f"edge {e.source}->{e.target}: negative lag")
            if e.lag > 0 and not self.time:
                out.append(f"edge {e.source}->{e.target}: lags need a time column")
            if e.lag == 0 and e.source == e.target:
                out.append(f"edge {e.source}->{e.target}: contemporaneous self-loop")
            if e.prior is not None and e.prior[0] > e.prior[1]:
                out.append(f"edge {e.source}->{e.target}: prior range is reversed")
        try:
            _ = self.endogenous_order
        except SpecError as exc:
            out.append(str(exc))
        for term in self.objective.terms:
            for name in term.variables:
                if name not in known:
                    out.append(f"objective: unknown variable {name!r}")
                elif self.variable(name).role == "latent":
                    out.append(f"objective: latent variable {name!r} is not observed")
        for x in self.experiments:
            if x.action not in known or self.variable(x.action).role != "action":
                out.append(f"experiment {x.name}: {x.action!r} is not an action")
            if x.outcome not in known or self.variable(x.outcome).role not in ENDOGENOUS:
                out.append(f"experiment {x.name}: {x.outcome!r} is not an outcome or state")
            if x.treated == x.control:
                out.append(f"experiment {x.name}: treated and control levels are equal")
            if x.source == "main" and not x.filter_column:
                out.append(f"experiment {x.name}: a main-source experiment needs filter_column")
        if self.privacy.k_min < 1:
            out.append("privacy.k_min must be at least 1")
        out += self._privacy_problems(known)
        out += self._scenario_problems(known)
        out += self._dynamics_problems(known)
        out += self._systems_problems(known)
        out += self._governance_problems(known)
        out += self._multiagent_problems(known)
        out += self._checks_problems(known)
        return out

    def _checks_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        c = self.checks
        if not c.active:
            return out
        if not self.time:
            out.append("checks: invariants and milestones need a time column")
        actions = {v.name for v in self.variables if v.role == "action"}
        levers = actions | set(self.order_levers)
        rules = {r.name for r in self.dynamics.rules}
        stocks = {x.name for x in self.systems if x.type == "inventory"}
        names = [x.name for x in c.invariants] + [x.name for x in c.milestones]
        if len(set(names)) != len(names) or not all(names):
            out.append("checks: names must be unique and not empty")
        if min(c.return_weight, c.milestone_weight) < 0:
            out.append("checks: weights must be >= 0")
        elif c.return_weight + (c.milestone_weight if c.milestones else 0.0) <= 0:
            out.append("checks: the weights must not all be 0")

        def pattern(where: str, p: EventPattern) -> None:
            if p.kind not in EVENT_KINDS:
                out.append(f"{where}: unknown event kind {p.kind!r}")
                return
            if p.kind == "preview":
                if p.name:
                    out.append(f"{where}: a preview names no lever, leave the name empty")
                return
            pool = levers if p.kind in LEVER_KINDS else rules if p.kind in RULE_KINDS else stocks
            if p.name and p.name not in pool:
                out.append(f"{where}: {p.name!r} cannot appear in {p.kind!r} events")
            if p.above is not None and p.below is not None and p.above >= p.below:
                out.append(f"{where}: above must be below below")
            sized = p.above is not None or p.below is not None
            if sized and not p.name and p.kind not in RULE_KINDS:
                out.append(f"{where}: a magnitude filter needs a name (its unit depends on it)")

        def condition(where: str, x: Condition) -> None:
            if x.variable in stocks:
                return
            if x.variable not in known:
                out.append(f"{where}: unknown variable {x.variable!r}")
            elif self.variable(x.variable).role in ("latent", "id", "ignore"):
                out.append(f"{where}: {x.variable!r} is not observed")

        for i in c.invariants:
            where = f"invariant {i.name}"
            if (i.event is None) == (i.condition is None):
                out.append(f"{where}: needs exactly one of event and condition")
            if i.event is not None:
                pattern(where, i.event)
            if i.condition is not None:
                condition(where, i.condition)
                if i.max or i.requires is not None:
                    out.append(f"{where}: max and requires apply to an event")
            if i.requires is not None:
                pattern(f"{where} (requires)", i.requires)
            if i.max < 0 or i.within < 0 or i.penalty < 0:
                out.append(f"{where}: max, within and penalty must be >= 0")
        seen: set[str] = set()
        for m in c.milestones:
            where = f"milestone {m.name}"
            if (m.event is None) == (m.condition is None):
                out.append(f"{where}: needs exactly one of event and condition")
            if m.event is not None:
                pattern(where, m.event)
            if m.condition is not None:
                condition(where, m.condition)
            if m.by is not None and m.by < 1:
                out.append(f"{where}: by counts periods from 1")
            if m.after and m.after not in seen:
                out.append(f"{where}: after must name a milestone listed before it")
            if m.credit <= 0:
                out.append(f"{where}: credit must be positive")
            seen.add(m.name)
        return out

    def _multiagent_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        m = self.multiagent
        if not m.active:
            return out
        if not self.time:
            out.append("multiagent: several agents need a time column")
        levers = {v.name for v in self.variables if v.role == "action"} | set(self.order_levers)
        systems = {x.name for x in self.systems}
        roles = {r.name for r in self.governance.roles}
        actors = {a.name for a in self.governance.actors}
        names = [a.name for a in m.agents]
        if len(set(names)) != len(names):
            out.append("multiagent: agent names must be unique")
        if self.governance.role:
            out.append("multiagent: each agent holds its own role; leave governance.role empty")
        if m.max_messages < 0 or m.max_chars < 1:
            out.append("multiagent: max_messages must be >= 0 and max_chars >= 1")
        for a in m.agents:
            where = f"agent {a.name}"
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", a.name):
                out.append(f"{where}: the name must be a plain identifier")
            if a.name in actors:
                out.append(f"{where}: an actor has the same name")
            if a.name == "all":
                out.append(f"{where}: 'all' is reserved (messages to every agent)")
            if not a.levers:
                out.append(f"{where}: needs at least one lever")
            for lever in a.levers:
                if lever not in levers:
                    out.append(f"{where}: {lever!r} is not a lever")
                if lever == "messages":
                    out.append(f"{where}: 'messages' is reserved, rename the lever")
            if a.role and a.role not in roles:
                out.append(f"{where}: unknown role {a.role!r}")
            for name in a.observe:
                if name in systems:
                    continue
                if name not in known:
                    out.append(f"{where}: cannot observe unknown {name!r}")
                elif self.variable(name).role in ("latent", "id", "ignore"):
                    out.append(f"{where}: {name!r} is not observed")
            o = a.objective
            for t in o.terms:
                for name in t.variables:
                    if name not in known or self.variable(name).role == "latent":
                        out.append(f"{where}: objective on unknown or latent {name!r}")
            for line, _ in o.ledger:
                if line not in LEDGER_LINES:
                    out.append(f"{where}: ledger line must be one of {LEDGER_LINES}")
            if o.ledger and not self.systems:
                out.append(f"{where}: ledger weights need systems")
        return out

    @property
    def order_levers(self) -> dict[str, str]:
        """Operational order levers of the stocks: {order lever: consumed variable}."""
        return {x.order: x.consumes for x in self.systems if x.type == "inventory"}

    def _governance_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        g = self.governance
        if not g.active and not g.actors and not g.role:
            return out
        actions = {v.name for v in self.variables if v.role == "action"}
        orders = set(self.order_levers)
        levers = actions | orders
        stocks = {x.name for x in self.systems if x.type == "inventory"}
        roles = [r.name for r in g.roles]
        if len(set(roles)) != len(roles) or not all(roles):
            out.append("governance: role names must be unique and not empty")
        if g.roles and g.role not in roles and (g.role or not self.multiagent.active):
            out.append(f"governance: role {g.role!r} is not among the roles")
        if g.role and not g.roles:
            out.append("governance: a role needs the roles section")
        for r in g.roles:
            for lever in r.levers:
                if lever != "*" and lever not in levers:
                    out.append(f"role {r.name}: {lever!r} is not a lever")
            limited = [x.lever for x in r.limits]
            if len(set(limited)) != len(limited):
                out.append(f"role {r.name}: a lever has two limits")
            for x in r.limits:
                if x.lever not in levers:
                    out.append(f"role {r.name}: limit on {x.lever!r}, not a lever")
                if x.min is not None and x.max is not None and x.min > x.max:
                    out.append(f"role {r.name}: limit on {x.lever} is reversed")
                if x.max_step is not None and x.max_step <= 0:
                    out.append(f"role {r.name}: max_step on {x.lever} must be positive")
                if x.max_step is not None and x.lever in orders:
                    out.append(f"role {r.name}: an order is decided anew, limit it with max")
        actors = [a.name for a in g.actors]
        if len(set(actors)) != len(actors) or not all(actors):
            out.append("governance: actor names must be unique and not empty")
        if set(actors) & set(roles):
            out.append("governance: an actor and a role share a name")
        for a in g.actors:
            if not 0.0 <= a.approve_rate <= 1.0:
                out.append(f"actor {a.name}: approve_rate must be in [0, 1]")
            if a.quota is not None and a.quota < 0:
                out.append(f"actor {a.name}: quota must be >= 0")
            for c in a.refuse_if:
                if c.variable in stocks:
                    continue
                if c.variable not in known:
                    out.append(f"actor {a.name}: unknown variable {c.variable!r}")
                elif self.variable(c.variable).role in ("latent", "id", "ignore"):
                    out.append(f"actor {a.name}: {c.variable!r} is not observed")
        approved = [x.lever for x in g.approvals]
        if len(set(approved)) != len(approved):
            out.append("governance: a lever has two approval rules")
        if g.approvals and not self.time:
            out.append("governance: approvals need a time column")
        for ap in g.approvals:
            if ap.lever not in levers:
                out.append(f"approval on {ap.lever!r}: not a lever")
            if ap.approver not in actors:
                out.append(f"approval on {ap.lever}: unknown approver {ap.approver!r}")
            if ap.delay < 0:
                out.append(f"approval on {ap.lever}: delay must be >= 0")
        return out

    def _dynamics_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        d = self.dynamics
        if not d.active:
            return out
        if not self.time:
            out.append("dynamics: delays and events need a time column")
        actions = {v.name for v in self.variables if v.role == "action"}
        levers = [x.lever for x in d.levers]
        if len(set(levers)) != len(levers):
            out.append("dynamics: a lever is listed twice")
        for x in d.levers:
            if x.lever not in actions:
                out.append(f"dynamics: {x.lever!r} is not an action")
            if x.delay < 0 or x.commit < 0 or x.switch_cost < 0:
                out.append(f"dynamics {x.lever}: delay, commit and switch_cost must be >= 0")
            if x.commit and not x.irreversible:
                out.append(f"dynamics {x.lever}: commit applies to an irreversible lever")
        names = [r.name for r in d.rules]
        if len(set(names)) != len(names):
            out.append("dynamics: duplicate rule names")
        for r in d.rules:
            if r.variable not in known:
                out.append(f"rule {r.name}: unknown variable {r.variable!r}")
            elif self.variable(r.variable).role in ("latent", "id", "ignore"):
                out.append(f"rule {r.name}: {r.variable!r} is not observed")
            if r.delay < 1:
                out.append(f"rule {r.name}: delay must be at least 1 period")
            if r.duration < 1:
                out.append(f"rule {r.name}: duration must be at least 1 period")
            if r.cost < 0:
                out.append(f"rule {r.name}: cost must be >= 0")
            for lever in r.lock:
                if lever not in actions:
                    out.append(f"rule {r.name}: {lever!r} is not an action")
        if d.preview_budget < 0 or d.preview_cost < 0:
            out.append("dynamics: preview_budget and preview_cost must be >= 0")
        return out

    def _systems_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        if not self.systems:
            return out
        actions = {v.name for v in self.variables if v.role == "action"}
        names = [x.name for x in self.systems]
        if len(set(names)) != len(names) or not all(names):
            out.append("systems: names must be unique and not empty")
        owned: list[str] = []
        orders: list[str] = []
        consumed: list[str] = []
        for x in self.systems:
            where = f"system {x.name}"
            if x.type not in SYSTEM_TYPES:
                out.append(f"{where}: type must be one of {SYSTEM_TYPES}")
                continue
            if x.type == "levers":
                owned += x.levers
                for lever in x.levers:
                    if lever not in actions:
                        out.append(f"{where}: {lever!r} is not an action")
            if x.type != "inventory":
                continue
            if not self.time:
                out.append(f"{where}: a stock needs a time column")
            if x.consumes not in known:
                out.append(f"{where}: unknown variable {x.consumes!r}")
            else:
                var = self.variable(x.consumes)
                if var.role not in ("outcome", "state") or var.type in ("binary", "categorical"):
                    out.append(f"{where}: {x.consumes!r} must be a continuous or count outcome")
            consumed.append(x.consumes)
            orders.append(x.order)
            if not x.order.isidentifier() or x.order in known:
                out.append(f"{where}: order must be a new plain name, not a variable")
            if not x.order_levels or min(x.order_levels) < 0 or 0 not in x.order_levels:
                out.append(f"{where}: order_levels must be >= 0 and include 0")
            if x.lead_time < 0 or x.initial < 0 or x.stockout_duration < 1:
                out.append(f"{where}: lead_time, initial >= 0 and stockout_duration >= 1")
            if x.capacity is not None and (x.capacity <= 0 or x.capacity < x.initial):
                out.append(f"{where}: capacity must be positive and hold the initial stock")
            if min(x.unit_cost, x.order_cost, x.holding_cost) < 0:
                out.append(f"{where}: costs must be >= 0")
            for lever in x.stockout_lock:
                if lever not in actions:
                    out.append(f"{where}: {lever!r} is not an action")
        if len(set(owned)) != len(owned):
            out.append("systems: a lever belongs to two systems")
        if len(set(orders)) != len(orders):
            out.append("systems: two stocks share an order lever")
        if len(set(consumed)) != len(consumed):
            out.append("systems: two stocks consume the same variable")
        return out

    def _privacy_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        p = self.privacy
        if p.shift_periods not in SHIFTS:
            out.append(f"privacy.shift_periods must be one of {SHIFTS}")
        if not 0.0 <= p.max_anchor <= 1.0:
            out.append("privacy.max_anchor must be in [0, 1]")
        for name in p.mask:
            if name not in known:
                out.append(f"privacy.mask: unknown variable {name!r}")
                continue
            var = self.variable(name)
            if var.type in ("binary", "categorical") or var.role in ("latent", "id", "ignore"):
                out.append(f"privacy.mask: {name!r} ({var.role}, {var.type}) cannot be rescaled")
        for name in p.alias_categories:
            if name != "*" and (name not in known or self.variable(name).type != "categorical"):
                out.append(f"privacy.alias_categories: {name!r} is not a categorical variable")
        g = self.governance
        renamable = (
            known
            | {self.entity, self.time}
            | {x.name for x in self.experiments}
            | {x.name for x in g.roles}
            | {x.name for x in g.actors}  # a role or actor may be named after a person
            | {x.name for x in self.multiagent.agents}
        )
        targets = [a.alias for a in p.aliases]
        for a in p.aliases:
            if a.name not in renamable:
                out.append(f"privacy.aliases: unknown name {a.name!r}")
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", a.alias):
                out.append(f"privacy.aliases: {a.alias!r} is not a plain identifier")
            if a.alias in renamable - {a.name}:
                out.append(f"privacy.aliases: {a.alias!r} collides with an existing name")
        if len(set(targets)) != len(targets):
            out.append("privacy.aliases: two names share an alias")
        return out

    def _scenario_problems(self, known: set[str]) -> list[str]:
        out: list[str] = []
        names = [s.name for s in self.scenarios]
        if len(set(names)) != len(names):
            out.append("scenarios: duplicate names")
        edges = {(e.source, e.target, e.lag) for e in self.edges}
        for sc in self.scenarios:
            if sc.weight <= 0:
                out.append(f"scenario {sc.name}: weight must be positive")
            if sc.noise_scale < 0:
                out.append(f"scenario {sc.name}: noise_scale must be non-negative")
            for d in sc.drivers:
                if d.variable not in known or self.variable(d.variable).role != "exogenous":
                    out.append(f"scenario {sc.name}: {d.variable!r} is not an exogenous driver")
            for x in sc.effects:
                if (x.source, x.target, x.lag) not in edges:
                    out.append(f"scenario {sc.name}: no edge {x.source}->{x.target} at lag {x.lag}")
        return out

    def validate(self) -> TwinSpec:
        problems = self.problems()
        if problems:
            raise SpecError("invalid twin spec:\n- " + "\n- ".join(problems))
        return self

    # -- serialization ---------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("base_dir")
        if not self.dynamics.active:
            d.pop("dynamics")  # specs without an event layer serialize as before
        if not (self.governance.active or self.governance.actors):
            d.pop("governance")
        if not self.multiagent.active:
            d.pop("multiagent")
        if not self.checks.active:
            d.pop("checks")
        d["spec_version"] = SPEC_VERSION
        return _drop_empty(d)

    def save(self, path: str | Path) -> None:
        path = Path(path)
        data = self.to_dict()
        if path.suffix.lower() in (".yaml", ".yml"):
            yaml: Any = importlib.import_module("yaml")
            path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        else:
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _drop_empty(d: dict[str, Any]) -> dict[str, Any]:
    keep: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            v = _drop_empty(v)
        elif isinstance(v, list):
            v = [_drop_empty(x) if isinstance(x, dict) else x for x in v]
        if v in (None, "", [], {}) and k not in ("variables", "name", "data"):
            continue
        keep[k] = v
    return keep


def _tuple(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _pair(value: Any) -> tuple[float, float] | None:
    if value is None:
        return None
    lo, hi = value
    return float(lo), float(hi)


def _variable(d: Mapping[str, Any]) -> Variable:
    levels = d.get("levels")
    return Variable(
        name=str(d["name"]),
        role=str(d.get("role", "ignore")),
        type=str(d.get("type", "continuous")),
        description=str(d.get("description", "")),
        unit=str(d.get("unit", "")),
        bounds=_pair(d.get("bounds")),
        levels=None if levels is None else tuple(float(x) for x in levels),
        cost=float(d.get("cost", 0.0)),
        default=None if d.get("default") is None else float(d["default"]),
    )


def _edge(d: Mapping[str, Any]) -> Edge:
    return Edge(
        source=str(d["source"]),
        target=str(d["target"]),
        lag=int(d.get("lag", 0)),
        prior=_pair(d.get("prior")),
    )


def _objective(d: Mapping[str, Any] | None) -> Objective:
    if not d:
        return Objective()
    terms = []
    for t in d.get("terms", ()):
        if isinstance(t, str):
            terms.append(ObjectiveTerm((t,)))
        else:
            terms.append(ObjectiveTerm(_tuple(t["variables"]), float(t.get("weight", 1.0))))
    return Objective(tuple(terms), str(d.get("description", "")))


def spec_from_dict(data: Mapping[str, Any], base_dir: str = "") -> TwinSpec:
    privacy = data.get("privacy") or {}
    spec = TwinSpec(
        name=str(data["name"]),
        data=str(data["data"]),
        variables=tuple(_variable(v) for v in data.get("variables", ())),
        objective=_objective(data.get("objective")),
        edges=tuple(_edge(e) for e in data.get("edges", ())),
        time=str(data.get("time", "")),
        freq=str(data.get("freq", "index")),
        entity=str(data.get("entity", "")),
        table=str(data.get("table", "")),
        experiments=tuple(
            Experiment(
                name=str(x["name"]),
                action=str(x["action"]),
                outcome=str(x["outcome"]),
                source=str(x.get("source", "main")),
                assignment=str(x.get("assignment", "")),
                treated=float(x.get("treated", 1.0)),
                control=float(x.get("control", 0.0)),
                filter_column=str(x.get("filter_column", "")),
                randomized=bool(x.get("randomized", True)),
            )
            for x in data.get("experiments", ())
        ),
        external=tuple(
            ExternalSource(
                path=str(s["path"]),
                on=_tuple(s["on"]),
                columns=_tuple(s.get("columns")),
                prefix=str(s.get("prefix", "")),
            )
            for s in data.get("external", ())
        ),
        privacy=_privacy(privacy),
        description=str(data.get("description", "")),
        default_graph=bool(data.get("default_graph", False)),
        scenarios=tuple(_scenario(x) for x in data.get("scenarios", ())),
        dynamics=_dynamics(data.get("dynamics") or {}),
        systems=tuple(_system(x) for x in data.get("systems") or ()),
        governance=_governance(data.get("governance") or {}),
        multiagent=_multiagent(data.get("multiagent") or {}),
        checks=_checks(data.get("checks") or {}),
        base_dir=base_dir,
    )
    return spec.validate()


def _privacy(d: Mapping[str, Any]) -> PrivacySpec:
    alias_categories = d.get("alias_categories", ())
    if alias_categories is True:
        alias_categories = ("*",)
    elif alias_categories is False:
        alias_categories = ()
    return PrivacySpec(
        identifiers=_tuple(d.get("identifiers")),
        drop=_tuple(d.get("drop")),
        detect_pii=bool(d.get("detect_pii", True)),
        k_min=int(d.get("k_min", 5)),
        allow_row_level_export=bool(d.get("allow_row_level_export", False)),
        synthetic_data=bool(d.get("synthetic_data", False)),
        alias_categories=_tuple(alias_categories),
        aliases=_aliases(d.get("aliases")),
        public_name=str(d.get("public_name", "")),
        public_description=str(d.get("public_description", "")),
        mask=_tuple(d.get("mask")),
        normalize_reward=bool(d.get("normalize_reward", False)),
        shift_periods=str(d.get("shift_periods", "") or ""),
        max_anchor=float(d.get("max_anchor", 0.5)),
        max_copy_share=float(d.get("max_copy_share", 0.01)),
    )


def _aliases(value: Any) -> tuple[Alias, ...]:
    """`{name: alias}`, `{name: {alias, description}}` or a list of `{name, alias, ...}`."""
    if not value:
        return ()
    items: list[Alias] = []
    if isinstance(value, Mapping):
        for name, target in value.items():
            if isinstance(target, Mapping):
                desc = target.get("description")
                items.append(
                    Alias(str(name), str(target["alias"]), None if desc is None else str(desc))
                )
            else:
                items.append(Alias(str(name), str(target)))
    else:
        for x in value:
            desc = x.get("description")
            items.append(
                Alias(str(x["name"]), str(x["alias"]), None if desc is None else str(desc))
            )
    return tuple(items)


def _scenario(d: Mapping[str, Any]) -> Scenario:
    return Scenario(
        name=str(d["name"]),
        weight=float(d.get("weight", 1.0)),
        drivers=tuple(
            DriverShift(str(x["variable"]), float(x.get("scale", 1.0)), float(x.get("shift", 0.0)))
            for x in d.get("drivers", ())
        ),
        noise_scale=float(d.get("noise_scale", 1.0)),
        effects=tuple(
            EffectOverride(
                str(x["source"]),
                str(x["target"]),
                int(x.get("lag", 0)),
                float(x.get("scale", 1.0)),
                None if x.get("value") is None else float(x["value"]),
            )
            for x in d.get("effects", ())
        ),
        description=str(d.get("description", "")),
    )


def _dynamics(d: Mapping[str, Any]) -> Dynamics:
    """`levers` as a mapping {lever: {delay, ...}} or a list of {lever, delay, ...}."""
    raw = d.get("levers") or ()
    items = [{"lever": k, **(v or {})} for k, v in raw.items()] if isinstance(raw, Mapping) else raw
    levers = tuple(
        LeverDynamics(
            lever=str(x["lever"]),
            delay=int(x.get("delay", 0)),
            switch_cost=float(x.get("switch_cost", 0.0)),
            irreversible=bool(x.get("irreversible", False)),
            commit=int(x.get("commit", 0)),
        )
        for x in items
    )
    rules = tuple(
        Rule(
            name=str(r["name"]),
            variable=str(r["variable"]),
            threshold=float(r["threshold"]),
            above=bool(r.get("above", True)),
            delay=int(r.get("delay", 1)),
            cost=float(r.get("cost", 0.0)),
            lock=_tuple(r.get("lock")),
            duration=int(r.get("duration", 1)),
            cancel_if_cleared=bool(r.get("cancel_if_cleared", False)),
            announce=bool(r.get("announce", False)),
            message=str(r.get("message", "")),
            hidden=bool(r.get("hidden", False)),
        )
        for r in d.get("rules", ())
    )
    return Dynamics(
        levers=levers,
        rules=rules,
        preview_budget=int(d.get("preview_budget", 0)),
        preview_cost=float(d.get("preview_cost", 0.0)),
    )


def _system(d: Mapping[str, Any]) -> System:
    capacity = d.get("capacity")
    return System(
        name=str(d["name"]),
        type=str(d["type"]),
        description=str(d.get("description", "")),
        levers=_tuple(d.get("levers")),
        consumes=str(d.get("consumes", "")),
        order=str(d.get("order", "")),
        order_levels=tuple(float(x) for x in d.get("order_levels") or ()),
        lead_time=int(d.get("lead_time", 0)),
        initial=float(d.get("initial", 0.0)),
        capacity=None if capacity is None else float(capacity),
        unit_cost=float(d.get("unit_cost", 0.0)),
        order_cost=float(d.get("order_cost", 0.0)),
        holding_cost=float(d.get("holding_cost", 0.0)),
        salvage=bool(d.get("salvage", True)),
        stockout_lock=_tuple(d.get("stockout_lock")),
        stockout_duration=int(d.get("stockout_duration", 1)),
        stockout_message=str(d.get("stockout_message", "")),
    )


def _opt(value: Any) -> float | None:
    return None if value is None else float(value)


def _governance(d: Mapping[str, Any]) -> Governance:
    """`limits` as a mapping {lever: {min, max, max_step}} or a list of {lever, ...}."""

    def limits(raw: Any) -> tuple[Limit, ...]:
        raw = raw or ()
        items = (
            [{"lever": k, **(v or {})} for k, v in raw.items()] if isinstance(raw, Mapping) else raw
        )
        return tuple(
            Limit(str(x["lever"]), _opt(x.get("min")), _opt(x.get("max")), _opt(x.get("max_step")))
            for x in items
        )

    roles = tuple(
        Role(
            name=str(r["name"]),
            levers=_tuple(r.get("levers")),
            limits=limits(r.get("limits")),
            description=str(r.get("description", "")),
        )
        for r in d.get("roles") or ()
    )
    actors = tuple(
        Actor(
            name=str(a["name"]),
            description=str(a.get("description", "")),
            approve_rate=float(a.get("approve_rate", 1.0)),
            refuse_if=tuple(_condition(c) for c in a.get("refuse_if") or ()),
            quota=None if a.get("quota") is None else int(a["quota"]),
            hidden=bool(a.get("hidden", False)),
            approve_message=str(a.get("approve_message", "")),
            refuse_message=str(a.get("refuse_message", "")),
        )
        for a in d.get("actors") or ()
    )
    approvals = tuple(
        Approval(
            lever=str(x["lever"]),
            approver=str(x["approver"]),
            above=_opt(x.get("above")),
            below=_opt(x.get("below")),
            delay=int(x.get("delay", 1)),
        )
        for x in d.get("approvals") or ()
    )
    return Governance(role=str(d.get("role", "")), roles=roles, approvals=approvals, actors=actors)


def _multiagent(d: Mapping[str, Any]) -> MultiAgent:
    """`ledger` weights as a mapping {line: weight} or a list of [line, weight] pairs."""

    def objective(o: Mapping[str, Any] | None) -> AgentObjective:
        o = o or {}
        raw = o.get("ledger") or ()
        pairs = raw.items() if isinstance(raw, Mapping) else raw
        return AgentObjective(
            team=float(o.get("team", 1.0)),
            terms=_objective({"terms": o.get("terms", ())}).terms,
            ledger=tuple((str(k), float(v)) for k, v in pairs),
            lever_costs=bool(o.get("lever_costs", False)),
            description=str(o.get("description", "")),
        )

    agents = tuple(
        AgentSpec(
            name=str(a["name"]),
            levers=_tuple(a.get("levers")),
            description=str(a.get("description", "")),
            role=str(a.get("role", "")),
            observe=_tuple(a.get("observe")),
            objective=objective(a.get("objective")),
        )
        for a in d.get("agents") or ()
    )
    return MultiAgent(
        agents=agents,
        max_messages=int(d.get("max_messages", 2)),
        max_chars=int(d.get("max_chars", 400)),
    )


def _condition(c: Mapping[str, Any]) -> Condition:
    return Condition(str(c["variable"]), float(c["threshold"]), bool(c.get("above", True)))


def _pattern(value: Any) -> EventPattern | None:
    """`"kind"`, `"kind:name"` or `{kind, name, above, below}`."""
    if value is None:
        return None
    if isinstance(value, str):
        kind, _, name = value.partition(":")
        return EventPattern(kind.strip(), name.strip())
    return EventPattern(
        kind=str(value["kind"]),
        name=str(value.get("name", "")),
        above=_opt(value.get("above")),
        below=_opt(value.get("below")),
    )


def _checks(d: Mapping[str, Any]) -> Checks:
    """Weights as `return_weight`/`milestone_weight` or `weights: {return, milestones}`."""
    weights = d.get("weights") or {}
    invariants = tuple(
        Invariant(
            name=str(x["name"]),
            description=str(x.get("description", "")),
            event=_pattern(x.get("event")),
            condition=None if x.get("condition") is None else _condition(x["condition"]),
            max=int(x.get("max", 0)),
            requires=_pattern(x.get("requires")),
            within=int(x.get("within", 0)),
            penalty=float(x.get("penalty", 0.0)),
            fatal=bool(x.get("fatal", False)),
        )
        for x in d.get("invariants") or ()
    )
    milestones = tuple(
        Milestone(
            name=str(x["name"]),
            description=str(x.get("description", "")),
            event=_pattern(x.get("event")),
            condition=None if x.get("condition") is None else _condition(x["condition"]),
            by=None if x.get("by") is None else int(x["by"]),
            after=str(x.get("after", "")),
            credit=float(x.get("credit", 1.0)),
        )
        for x in d.get("milestones") or ()
    )
    return Checks(
        invariants=invariants,
        milestones=milestones,
        in_reward=bool(d.get("in_reward", True)),
        show=bool(d.get("show", True)),
        return_weight=float(d.get("return_weight", weights.get("return", 1.0))),
        milestone_weight=float(d.get("milestone_weight", weights.get("milestones", 1.0))),
    )


def load_spec(path: str | Path) -> TwinSpec:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        yaml: Any = importlib.import_module("yaml")
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    return spec_from_dict(data, str(path.parent.resolve()))


# -- drafting ---------------------------------------------------------------------------------
_TIME_NAMES = re.compile(r"^(date|time|timestamp|datetime|jour|day|mois|month|period|week|ds)$")
_ID_NAMES = re.compile(r"(^id$|_id$|^id_|uuid|code$|^key$)", re.IGNORECASE)
_ISO = re.compile(r"^\d{4}-\d{2}(-\d{2})?([T ]\d{2}:\d{2}(:\d{2})?)?$")


def _looks_like_time(name: str, column: Any) -> bool:
    if _TIME_NAMES.match(name.lower()):
        return True
    if is_numeric(column):
        return False
    sample = [str(x) for x in column[:200] if str(x)]
    return bool(sample) and all(_ISO.match(x) for x in sample)


def _kind(column: Any) -> str:
    if not is_numeric(column):
        levels = {x for x in column.tolist() if x}
        return "categorical" if 1 < len(levels) <= 20 else "text"
    x = column[~np.isnan(column)]
    if len(x) == 0:
        return "empty"
    uniques = np.unique(x)
    if set(uniques.tolist()) <= {0.0, 1.0}:
        return "binary"
    if np.all(x >= 0) and np.all(np.equal(np.floor(x), x)):
        return "count"
    return "continuous"


def default_edges(
    actions: Sequence[str],
    drivers: Sequence[str],
    endogenous: Sequence[str],
    time_series: bool,
) -> tuple[Edge, ...]:
    """Every action and driver into every endogenous variable, plus each endogenous
    variable's own lag when there is a time axis."""
    edges: list[Edge] = []
    for y in endogenous:
        edges += [Edge(a, y) for a in actions]
        edges += [Edge(x, y) for x in drivers]
        if time_series:
            edges.append(Edge(y, y, lag=1))
    return tuple(edges)


def infer_spec(
    table: Table,
    *,
    data: str,
    name: str = "twin",
    time: str | None = None,
    entity: str | None = None,
    actions: Iterable[str] = (),
    outcomes: Iterable[str] = (),
    freq: str | None = None,
) -> tuple[TwinSpec, list[str]]:
    """Draft a spec from a table. Returns the spec and the review notes the data owner must
    address (the default graph above all)."""
    notes: list[str] = []
    cols = table.columns
    if time is None:
        time = next((c for c in cols if _looks_like_time(c, cols[c])), "")
        if time:
            notes.append(f"time column guessed: {time!r}")
    if entity is None:
        entity = next(
            (c for c in cols if c != time and _ID_NAMES.search(c) and not is_numeric(cols[c])),
            "",
        )
        if entity:
            notes.append(f"entity column guessed: {entity!r}")
    actions, outcomes = list(actions), list(outcomes)
    for n in (*actions, *outcomes):
        table.column(n)
    variables: list[Variable] = []
    for c, col in cols.items():
        if c in (time, entity):
            continue
        kind = _kind(col)
        if c in actions:
            vtype = "binary" if kind == "binary" else "continuous"
            x = col[~np.isnan(col)] if is_numeric(col) else np.array([])
            levels = None
            if vtype == "continuous" and len(x):
                levels = tuple(
                    float(q) for q in np.unique(np.quantile(x, [0.1, 0.3, 0.5, 0.7, 0.9]))
                )
            default = float(np.median(x)) if len(x) and vtype == "continuous" else 0.0
            variables.append(Variable(c, "action", vtype, levels=levels, default=default))
        elif c in outcomes:
            variables.append(Variable(c, "outcome", "count" if kind == "count" else kind))
        elif _ID_NAMES.search(c) or kind in ("text", "empty"):
            variables.append(Variable(c, "ignore", "continuous"))
        elif kind == "categorical":
            variables.append(Variable(c, "covariate", "categorical"))
        else:
            variables.append(Variable(c, "exogenous", kind))
    if not actions:
        notes.append("no action declared: the twin can forecast but agents cannot act")
    if not outcomes:
        notes.append("no outcome declared: nothing to model or to reward")
    drivers = [v.name for v in variables if v.role in ("exogenous", "covariate")]
    edges = default_edges(actions, drivers, outcomes, bool(time))
    if outcomes:
        notes.append(
            "DEFAULT GRAPH: every action and driver points to every outcome. Review it and "
            "declare latent confounders, otherwise effects rest on an unreviewed "
            "no-confounding assumption."
        )
    objective = Objective(tuple(ObjectiveTerm((y,)) for y in outcomes[:1]))
    if outcomes:
        notes.append(f"objective drafted as: maximize {outcomes[0]!r}; set its sign and terms")
    if freq is None:
        freq = "D" if time and not is_numeric(cols[time]) else "index"
    spec = TwinSpec(
        name=name,
        data=data,
        variables=tuple(variables),
        objective=objective,
        edges=edges,
        time=time,
        freq=freq,
        entity=entity,
        default_graph=True,
    )
    return spec.validate(), notes


def with_edges(spec: TwinSpec, edges: Sequence[Edge]) -> TwinSpec:
    """Same spec with a reviewed graph (clears the default-graph flag)."""
    return replace(spec, edges=tuple(edges), default_graph=False).validate()
