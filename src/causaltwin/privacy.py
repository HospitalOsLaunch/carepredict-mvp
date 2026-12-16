"""Pseudonymization and disclosure control, run where the data live (the owner's enclave).

- Identifier columns, the entity column included, become HMAC-SHA256 tokens under a secret
  key. The key is never written to any output.
- Columns that look like direct identifiers (names, e-mails, phone numbers, IBAN, French NIR,
  IP addresses), found by name or by value, are dropped unless the spec declares them as
  identifiers. Detection fails closed: a column the spec uses as a variable and that looks
  like PII stops the build.
- Small cells: categories with fewer than `k_min` rows are merged into `_other`.
- Replacement of sensitive internal data (all keyed, all reversible only in the enclave):
  - category labels become keyed aliases (`region_3`), in an order that reveals nothing;
  - internal column and experiment names become public aliases;
  - sensitive magnitudes are rescaled to an index (mean |x| = 100), coherently in the
    data, the spec (levels, bounds, costs, priors, objective weights) and the experiments;
  - period labels are shifted by a keyed offset that keeps the weekday (or the season).

Pseudonymized data are still personal data wherever they describe people (GDPR):
pseudonymization reduces exposure, it does not anonymize. Row-level exports leave the
enclave only when the spec allows them explicitly (`allow_row_level_export`).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from .spec import (
    LEVER_KINDS,
    RULE_KINDS,
    SYSTEM_KINDS,
    Condition,
    DriverShift,
    Edge,
    EffectOverride,
    EventPattern,
    Experiment,
    ObjectiveTerm,
    Scenario,
    TwinSpec,
    Variable,
)
from .table import Table, is_numeric, key_text

MIN_KEY_BYTES = 32
KEY_ENV = "CAUSALTWIN_KEY"
DEMO_KEY = b"causaltwin-demo-key-public-never-use-on-real-data!!"
OTHER = "_other"

_NAME_HINTS = re.compile(
    r"(e?mail|phone|telephone|(^|_)tel(_|$)|mobile|first.?name|last.?name|surname|prenom|nom$|^nom|"
    r"full.?name|address|adresse|iban|bic|ssn|nir|secu|birth|naissance|passport|ip.?addr)",
    re.IGNORECASE,
)
_VALUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$"),
    "phone": re.compile(r"^\+?[\d][\d .()-]{7,}\d$"),
    "iban": re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9 ]{11,30}$"),
    "fr_nir": re.compile(r"^[12]\d{2}(0[1-9]|1[0-2])\d{8}(\d{2})?$"),
    "ipv4": re.compile(r"^(\d{1,3}\.){3}\d{1,3}$"),
}


class PrivacyError(ValueError):
    """The build or the export would expose sensitive data; `report` holds the audit."""

    def __init__(self, message: str, report: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.report = dict(report) if report is not None else None


@dataclass(frozen=True)
class PiiFinding:
    column: str
    reason: str
    share: float  # share of sampled non-empty cells matching the reason (1.0 for a name hint)


@dataclass
class PrivacyReport:
    pseudonymized: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    findings: list[PiiFinding] = field(default_factory=list)
    merged_small_cells: dict[str, int] = field(default_factory=dict)
    k_min: int = 5
    demo_key: bool = False
    rows: int = 0
    aliased_categories: list[str] = field(default_factory=list)
    kept_columns: int = 0
    minimized_columns: int = 0
    masked: list[str] = field(default_factory=list)
    aliased_names: int = 0
    shifted_periods: str = ""
    # enclave-only (never serialized): raw values and keyed lookups
    raw_tokens: set[str] = field(default_factory=set, repr=False)
    category_maps: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)

    def rename(self, mapping: Mapping[str, str]) -> None:
        """Public names in the report (after aliasing)."""
        self.pseudonymized = [mapping.get(n, n) for n in self.pseudonymized]
        self.aliased_categories = [mapping.get(n, n) for n in self.aliased_categories]
        self.masked = [mapping.get(n, n) for n in self.masked]
        self.merged_small_cells = {mapping.get(k, k): v for k, v in self.merged_small_cells.items()}

    def to_dict(self) -> dict[str, Any]:
        return {
            "pseudonymized_columns": self.pseudonymized,
            "dropped_columns": self.dropped,
            "pii_findings": [f.__dict__ for f in self.findings],
            "merged_small_cells": self.merged_small_cells,
            "k_min": self.k_min,
            "demo_key": self.demo_key,
            "rows": self.rows,
            "data_minimization": {
                "kept_columns": self.kept_columns,
                "removed_columns": self.minimized_columns,
            },
            "aliased_categories": self.aliased_categories,
            "masked_variables": self.masked,
            "aliased_names": self.aliased_names,
            "shifted_periods": self.shifted_periods or None,
            "statement": (
                "pseudonymized, not anonymized: re-identification risk must be assessed "
                "before any row-level data leaves the owner's environment"
            ),
        }


def load_key(env: str = KEY_ENV) -> bytes:
    """Secret key from an environment variable (at least 32 bytes)."""
    value = os.environ.get(env, "")
    key = value.encode()
    if len(key) < MIN_KEY_BYTES:
        raise PrivacyError(
            f"set {env} to a secret of at least {MIN_KEY_BYTES} bytes (the key never leaves "
            "the enclave and is never written to an output)"
        )
    return key


class Pseudonymizer:
    def __init__(self, key: bytes, namespace: str) -> None:
        if len(key) < MIN_KEY_BYTES:
            raise PrivacyError(f"pseudonymization key shorter than {MIN_KEY_BYTES} bytes")
        self._key = key
        self.namespace = namespace

    def token(self, column: str, value: Any) -> str:
        text = "" if value is None else str(value)
        if text == "":
            return ""
        message = f"{self.namespace}\x1f{column}\x1f{text}".encode()
        digest = hmac.new(self._key, message, hashlib.sha256).hexdigest()
        return f"{column[:3]}_{digest[:16]}"


def detect_pii(table: Table, sample: int = 500, threshold: float = 0.5) -> list[PiiFinding]:
    """Columns that look like direct identifiers, by name or by value."""
    out: list[PiiFinding] = []
    for name, col in table.columns.items():
        if _NAME_HINTS.search(name):
            out.append(PiiFinding(name, "name", 1.0))
            continue
        numeric = is_numeric(col)
        if numeric:  # only a social security number can hide in a numeric column
            cells = [f"{int(v)}" for v in col[:sample] if not np.isnan(v) and float(v).is_integer()]
        else:
            cells = [str(v) for v in col[:sample] if str(v)]
        if not cells:
            continue
        for reason, pattern in _VALUE_PATTERNS.items():
            if numeric and reason != "fr_nir":
                continue
            share = sum(1 for c in cells if _matches(reason, pattern, c)) / len(cells)
            if share >= threshold:
                out.append(PiiFinding(name, reason, round(share, 3)))
                break
    return out


def _matches(reason: str, pattern: re.Pattern[str], cell: str) -> bool:
    if not pattern.match(cell):
        return False
    if reason == "phone":  # at least 9 digits: dates (8 digits) and small codes do not match
        return sum(ch.isdigit() for ch in cell) >= 9
    return True


def merge_small_cells(values: Any, k_min: int) -> tuple[Any, int]:
    """Replace categories with fewer than k_min rows by `_other`; returns the number of
    categories merged."""
    counts = Counter(str(v) for v in values if str(v))
    small = {c for c, n in counts.items() if n < k_min}
    if not small:
        return values, 0
    out = np.array([OTHER if str(v) in small else v for v in values], dtype=object)
    return out, len(small)


def apply_privacy(
    table: Table, spec: TwinSpec, key: bytes, demo_key: bool = False
) -> tuple[Table, PrivacyReport]:
    """Pseudonymize identifiers, drop direct identifiers and merge small categories."""
    policy = spec.privacy
    report = PrivacyReport(k_min=policy.k_min, demo_key=demo_key, rows=table.n_rows)
    used = {v.name for v in spec.variables if v.role not in ("ignore", "id")} | {spec.time}
    identifiers = set(policy.identifiers) | ({spec.entity} if spec.entity else set())
    drop = set(policy.drop)
    if policy.detect_pii:
        report.findings = detect_pii(table)
        for finding in report.findings:
            if finding.column in identifiers or finding.column in drop:
                continue
            if finding.column in used:
                raise PrivacyError(
                    f"column {finding.column!r} looks like a direct identifier "
                    f"({finding.reason}) and is used as a variable: declare it under "
                    "privacy.identifiers, or remove it from the variables"
                )
            drop.add(finding.column)
    present_drop = sorted(d for d in drop if d in table.columns)
    table = table.drop(present_drop)
    report.dropped = present_drop
    pseudo = Pseudonymizer(key, spec.name)
    for name in sorted(identifiers):
        if name not in table.columns:
            continue
        col = table.column(name)
        report.raw_tokens.update(key_text(v) for v in col if key_text(v))
        tokens = np.array([pseudo.token(name, _cell(v)) for v in col], dtype=object)
        table = table.with_column(name, tokens)
        report.pseudonymized.append(name)
    categorical = {v.name for v in spec.variables if v.type == "categorical"}
    for name in sorted(categorical & set(table.columns)):
        col = table.column(name)
        if is_numeric(col):
            continue
        merged, n = merge_small_cells(col, policy.k_min)
        if n:
            table = table.with_column(name, merged)
            report.merged_small_cells[name] = n
    wanted = categorical if "*" in policy.alias_categories else set(policy.alias_categories)
    public = {a.name: a.alias for a in policy.aliases}
    for name in sorted(wanted & set(table.columns)):
        col = table.column(name)
        mapping = alias_labels(pseudo, name, col, public.get(name, name))
        table = table.with_column(
            name, np.array([mapping.get(key_text(v), key_text(v)) for v in col], dtype=object)
        )
        report.category_maps[name] = mapping
        report.raw_tokens.update(mapping)
        report.aliased_categories.append(name)
    return table, report


def alias_labels(pseudo: Pseudonymizer, column: str, values: Any, prefix: str) -> dict[str, str]:
    """Keyed aliases of category labels: `prefix_1`, `prefix_2`... in an order fixed by the
    key (neither alphabetical nor by frequency). `_other` keeps its name."""
    labels = sorted({key_text(v) for v in values if key_text(v)} - {OTHER})
    labels.sort(key=lambda lv: pseudo.token(column, lv))
    return {lv: f"{prefix}_{i + 1}" for i, lv in enumerate(labels)}


# -- sensitive magnitudes: rescaling to an index ------------------------------------------------
def mask_factors(table: Table, names: tuple[str, ...]) -> dict[str, float]:
    """Factor a of each masked variable such that mean |a x| = 100."""
    out: dict[str, float] = {}
    for name in names:
        x = np.abs(table.numeric(name))
        m = float(np.nanmean(x)) if np.isfinite(x).any() else 0.0
        out[name] = 100.0 / m if m > 0 else 1.0
    return out


def apply_mask(table: Table, factors: Mapping[str, float]) -> Table:
    for name, a in factors.items():
        table = table.with_column(name, table.numeric(name) * a)
    return table


def mask_spec(
    spec: TwinSpec, factors: Mapping[str, float], table: Table | None = None
) -> tuple[TwinSpec, float]:
    """The spec in masked units: levels, bounds, defaults, costs, priors, experiment levels,
    objective weights and scenario shifts. With `normalize_reward`, the objective and the
    costs are rescaled so that the largest objective term averages 100 on the table; the
    reward factor is returned (1.0 otherwise). Neither factor ever leaves the enclave."""

    def a(name: str) -> float:
        return factors.get(name, 1.0)

    def scaled(x: float | None, k: float) -> float | None:
        return None if x is None else x * k

    variables = []
    for v in spec.variables:
        k = a(v.name)
        variables.append(
            replace(
                v,
                bounds=None if v.bounds is None else (v.bounds[0] * k, v.bounds[1] * k),
                levels=None if v.levels is None else tuple(x * k for x in v.levels),
                default=scaled(v.default, k),
                cost=v.cost / k,
            )
        )
    edges = [
        replace(
            e,
            prior=None
            if e.prior is None
            else (e.prior[0] * a(e.target) / a(e.source), e.prior[1] * a(e.target) / a(e.source)),
        )
        for e in spec.edges
    ]
    terms = []
    for t in spec.objective.terms:
        k = float(np.prod([a(n) for n in t.variables]))
        terms.append(replace(t, weight=t.weight / k))
    experiments = [
        replace(x, treated=x.treated * a(x.action), control=x.control * a(x.action))
        for x in spec.experiments
    ]
    scenarios = [
        replace(
            sc,
            drivers=tuple(replace(d, shift=d.shift * a(d.variable)) for d in sc.drivers),
            effects=tuple(
                replace(x, value=scaled(x.value, a(x.target) / a(x.source))) for x in sc.effects
            ),
        )
        for sc in spec.scenarios
    ]
    reward = 1.0
    if spec.privacy.normalize_reward and table is not None and terms:
        sizes = []
        for t in terms:
            prod = np.full(table.n_rows, abs(t.weight))
            for n in t.variables:
                prod = prod * np.abs(np.nan_to_num(table.numeric(n)))
            sizes.append(float(np.mean(prod)))
        top = max(sizes)
        reward = 100.0 / top if top > 0 else 1.0
        terms = [replace(t, weight=t.weight * reward) for t in terms]
        variables = [replace(v, cost=v.cost * reward) for v in variables]
    d = spec.dynamics
    dynamics = replace(
        d,
        levers=tuple(replace(x, switch_cost=x.switch_cost * reward) for x in d.levers),
        rules=tuple(
            replace(r, threshold=r.threshold * a(r.variable), cost=r.cost * reward) for r in d.rules
        ),
        preview_cost=d.preview_cost * reward,
    )
    systems = []
    for x in spec.systems:
        k = a(x.consumes) if x.type == "inventory" else 1.0
        systems.append(
            replace(
                x,
                order_levels=tuple(v * k for v in x.order_levels),
                initial=x.initial * k,
                capacity=None if x.capacity is None else x.capacity * k,
                unit_cost=x.unit_cost * reward / k,
                order_cost=x.order_cost * reward,
                holding_cost=x.holding_cost * reward / k,
            )
        )
    orders = spec.order_levers

    def lever(name: str) -> float:  # an order is in units of the outcome it replenishes
        return a(orders[name]) if name in orders else a(name)

    def condition(c: Condition) -> Condition:
        stock = next((x for x in spec.systems if x.name == c.variable), None)
        k = a(stock.consumes) if stock is not None else a(c.variable)
        return replace(c, threshold=c.threshold * k)

    g = spec.governance
    governance = replace(
        g,
        roles=tuple(
            replace(
                r,
                limits=tuple(
                    replace(
                        x,
                        min=scaled(x.min, lever(x.lever)),
                        max=scaled(x.max, lever(x.lever)),
                        max_step=scaled(x.max_step, lever(x.lever)),
                    )
                    for x in r.limits
                ),
            )
            for r in g.roles
        ),
        approvals=tuple(
            replace(x, above=scaled(x.above, lever(x.lever)), below=scaled(x.below, lever(x.lever)))
            for x in g.approvals
        ),
        actors=tuple(
            replace(x, refuse_if=tuple(condition(c) for c in x.refuse_if)) for x in g.actors
        ),
    )

    def agent_terms(ts: tuple[ObjectiveTerm, ...]) -> tuple[ObjectiveTerm, ...]:
        # as the objective: masked units, then the reward factor (ledger weights need none:
        # the ledger is already in reward units)
        return tuple(
            replace(t, weight=t.weight * reward / float(np.prod([a(n) for n in t.variables])))
            for t in ts
        )

    m = spec.multiagent
    multiagent = replace(
        m,
        agents=tuple(
            replace(x, objective=replace(x.objective, terms=agent_terms(x.objective.terms)))
            for x in m.agents
        ),
    )
    consumed = {x.name: x.consumes for x in spec.systems if x.type == "inventory"}

    def pattern(p: EventPattern | None) -> EventPattern | None:
        # the magnitude of an entry: a lever level, units of a stock, or a cost
        if p is None or (p.above is None and p.below is None):
            return p
        if p.kind in LEVER_KINDS:
            k = lever(p.name)
        elif p.kind in SYSTEM_KINDS:
            k = a(consumed.get(p.name, ""))
        else:
            k = reward if p.kind in RULE_KINDS else 1.0
        return replace(p, above=scaled(p.above, k), below=scaled(p.below, k))

    c = spec.checks
    checks = replace(
        c,
        invariants=tuple(
            replace(
                x,
                event=pattern(x.event),
                requires=pattern(x.requires),
                condition=None if x.condition is None else condition(x.condition),
                penalty=x.penalty * reward,
            )
            for x in c.invariants
        ),
        milestones=tuple(
            replace(
                x,
                event=pattern(x.event),
                condition=None if x.condition is None else condition(x.condition),
            )
            for x in c.milestones
        ),
    )
    out = replace(
        spec,
        variables=tuple(variables),
        edges=tuple(edges),
        objective=replace(spec.objective, terms=tuple(terms)),
        experiments=tuple(experiments),
        scenarios=tuple(scenarios),
        dynamics=dynamics,
        systems=tuple(systems),
        governance=governance,
        multiagent=multiagent,
        checks=checks,
    )
    return out.validate(), reward


# -- public names --------------------------------------------------------------------------------
def public_names(spec: TwinSpec) -> dict[str, str]:
    return {a.name: a.alias for a in spec.privacy.aliases}


def rename_spec(spec: TwinSpec) -> TwinSpec:
    """The public spec: internal names replaced by their aliases, alias table removed, data
    paths hidden, public name and description in place of the internal ones."""
    p = spec.privacy
    mapping = public_names(spec)
    descriptions = {a.name: a.description for a in p.aliases if a.description is not None}
    active = bool(mapping or p.public_name)

    def r(name: str) -> str:
        return mapping.get(name, name)

    variables = tuple(
        Variable(
            r(v.name),
            v.role,
            v.type,
            descriptions.get(v.name, v.description),
            v.unit,
            v.bounds,
            v.levels,
            v.cost,
            v.default,
        )
        for v in spec.variables
    )
    edges = tuple(Edge(r(e.source), r(e.target), e.lag, e.prior) for e in spec.edges)
    terms = tuple(
        ObjectiveTerm(tuple(r(n) for n in t.variables), t.weight) for t in spec.objective.terms
    )
    experiments = tuple(
        Experiment(
            r(x.name),
            r(x.action),
            r(x.outcome),
            "enclave" if active and x.source != "main" else x.source,
            r(x.assignment),
            x.treated,
            x.control,
            r(x.filter_column),
            x.randomized,
        )
        for x in spec.experiments
    )
    scenarios = tuple(
        Scenario(
            sc.name,
            sc.weight,
            tuple(DriverShift(r(d.variable), d.scale, d.shift) for d in sc.drivers),
            sc.noise_scale,
            tuple(
                EffectOverride(r(x.source), r(x.target), x.lag, x.scale, x.value)
                for x in sc.effects
            ),
            sc.description,
        )
        for sc in spec.scenarios
    )
    d = spec.dynamics
    words = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\b") if words else None

    def text(message: str) -> str:
        return pattern.sub(lambda m: mapping[m.group(0)], message) if pattern else message

    dynamics = replace(
        d,
        levers=tuple(replace(x, lever=r(x.lever)) for x in d.levers),
        rules=tuple(
            replace(
                x,
                variable=r(x.variable),
                lock=tuple(r(n) for n in x.lock),
                message=text(x.message),
            )
            for x in d.rules
        ),
    )
    systems = tuple(
        replace(
            x,
            description=text(x.description),
            levers=tuple(r(n) for n in x.levers),
            consumes=r(x.consumes) if x.consumes else "",
            stockout_lock=tuple(r(n) for n in x.stockout_lock),
            stockout_message=text(x.stockout_message),
        )
        for x in spec.systems
    )
    g = spec.governance
    governance = replace(
        g,
        role=r(g.role),
        roles=tuple(
            replace(
                x,
                name=r(x.name),
                levers=tuple(r(n) for n in x.levers),
                limits=tuple(replace(m, lever=r(m.lever)) for m in x.limits),
                description=text(x.description),
            )
            for x in g.roles
        ),
        approvals=tuple(replace(x, lever=r(x.lever), approver=r(x.approver)) for x in g.approvals),
        actors=tuple(
            replace(
                x,
                name=r(x.name),
                description=text(x.description),
                refuse_if=tuple(replace(c, variable=r(c.variable)) for c in x.refuse_if),
                approve_message=text(x.approve_message),
                refuse_message=text(x.refuse_message),
            )
            for x in g.actors
        ),
    )
    m = spec.multiagent
    multiagent = replace(
        m,
        agents=tuple(
            replace(
                x,
                name=r(x.name),
                levers=tuple(r(n) for n in x.levers),
                description=text(x.description),
                role=r(x.role) if x.role else "",
                observe=tuple(r(n) for n in x.observe),
                objective=replace(
                    x.objective,
                    terms=tuple(
                        ObjectiveTerm(tuple(r(n) for n in t.variables), t.weight)
                        for t in x.objective.terms
                    ),
                    description=text(x.objective.description),
                ),
            )
            for x in m.agents
        ),
    )

    def renamed(x: EventPattern | None) -> EventPattern | None:
        return None if x is None else replace(x, name=r(x.name) if x.name else "")

    def variable_of(x: Condition | None) -> Condition | None:
        return None if x is None else replace(x, variable=r(x.variable))

    c = spec.checks
    checks = replace(
        c,
        invariants=tuple(
            replace(
                x,
                description=text(x.description),
                event=renamed(x.event),
                requires=renamed(x.requires),
                condition=variable_of(x.condition),
            )
            for x in c.invariants
        ),
        milestones=tuple(
            replace(
                x,
                description=text(x.description),
                event=renamed(x.event),
                condition=variable_of(x.condition),
            )
            for x in c.milestones
        ),
    )
    privacy = replace(
        p,
        identifiers=tuple(r(n) for n in p.identifiers),
        drop=(),
        alias_categories=tuple(n if n == "*" else r(n) for n in p.alias_categories),
        aliases=(),
        public_name="",
        public_description="",
        mask=tuple(r(n) for n in p.mask),
    )
    return replace(
        spec,
        name=p.public_name or spec.name,
        description=p.public_description if p.public_name else spec.description,
        data="enclave" if active else spec.data,
        table="" if active else spec.table,
        external=() if active else spec.external,
        variables=variables,
        edges=edges,
        objective=replace(spec.objective, terms=terms),
        experiments=experiments,
        scenarios=scenarios,
        dynamics=dynamics,
        systems=systems,
        governance=governance,
        multiagent=multiagent,
        checks=checks,
        time=r(spec.time),
        entity=r(spec.entity),
        privacy=privacy,
        base_dir="" if active else spec.base_dir,
    ).validate()


def internal_names(spec: TwinSpec) -> set[str]:
    """Names that must not appear in any output once aliased."""
    out = {a.name for a in spec.privacy.aliases if a.name != a.alias}
    if spec.privacy.public_name and spec.privacy.public_name != spec.name:
        out.add(spec.name)
    return out


# -- period labels --------------------------------------------------------------------------------
def period_offset(key: bytes, namespace: str, freq: str, mode: str) -> int:
    """Keyed, non-zero shift of the period labels. `weekday` keeps the day of the week
    (multiples of 7 days, up to two years); `season` keeps the time of year (multiples of
    364 days, 52 weeks or 12 months, up to nine years). Hours shift by whole days."""
    if not mode:
        return 0
    digest = hmac.new(key, f"{namespace}\x1fperiod-shift".encode(), hashlib.sha256).digest()
    h = int.from_bytes(digest[:8], "big")
    sign = -1 if h & 1 else 1
    if mode == "weekday":
        k = (h >> 1) % 104 + 1
        unit = {"D": 7, "H": 7 * 24, "W": 1, "M": 1, "index": 1}[freq]
        if freq == "M":
            k = (h >> 1) % 11 + 1
    else:
        k = (h >> 1) % 9 + 1
        unit = {"D": 364, "H": 364 * 24, "W": 52, "M": 12, "index": 1}[freq]
    return sign * k * unit


def _cell(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


@dataclass
class Enclave:
    """What stays in the owner's environment: never written to an export. `tokens` are the
    raw strings (identifiers, category labels, internal names) that the export audit looks
    for; the factors translate masked values back."""

    tokens: set[str] = field(default_factory=set, repr=False)
    factors: dict[str, float] = field(default_factory=dict, repr=False)
    reward_factor: float = 1.0
    offset: int = 0
    category_maps: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    aliases: dict[str, str] = field(default_factory=dict)

    def owner_file(self) -> dict[str, Any]:
        """Lookup tables for the data owner (`private/`), to translate results back."""
        return {
            "warning": "enclave only: never share this file; it reverses the aliases and masks",
            "aliases": self.aliases,
            "category_aliases": self.category_maps,
            "mask_factors": self.factors,
            "mask_rule": "original value = masked value / factor",
            "reward_factor": self.reward_factor,
            "period_offset": self.offset,
        }
