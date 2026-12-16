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
  join, and the privacy rules.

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
class PrivacySpec:
    identifiers: tuple[str, ...] = ()  # HMAC-pseudonymized (the entity column always is)
    drop: tuple[str, ...] = ()
    detect_pii: bool = True
    k_min: int = 5
    allow_row_level_export: bool = False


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
        privacy=PrivacySpec(
            identifiers=_tuple(privacy.get("identifiers")),
            drop=_tuple(privacy.get("drop")),
            detect_pii=bool(privacy.get("detect_pii", True)),
            k_min=int(privacy.get("k_min", 5)),
            allow_row_level_export=bool(privacy.get("allow_row_level_export", False)),
        ),
        description=str(data.get("description", "")),
        default_graph=bool(data.get("default_graph", False)),
        base_dir=base_dir,
    )
    return spec.validate()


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
