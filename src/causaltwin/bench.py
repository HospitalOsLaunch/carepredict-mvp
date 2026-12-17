"""Bench v4: the four pillars of the enterprise environment together, preregistered.

The plan is `docs/causaltwin/PREREGISTRATION_BANC_V4.md`; the commit that introduced it, before
any of this code, is authoritative. This module implements it as written:

- a cluster is a profile (A reference, B tight logistics, C strict governance) and a data seed
  of its own: each cluster draws its own synthetic retail data and identifies its own twin;
- two tracks play the same episodes on that twin (same seed, entity, start and exogenous
  future): solo, one store manager (pillars 1, 2 and 4), and team, a commercial and a supply
  agent with their own views and objectives (the four pillars);
- the episode grade is the pillar-4 grader's (`checks.GRADER_SOURCE`, the exported
  `episode_grader.py`), recomputed from the raw counts of every episode;
- gates: fidelity per cluster (the only exclusion), then the validity of the bench on the
  reference policies, before any call to a model;
- criteria: principal (team model minus observed practice), secondary S1 to S3 under Holm,
  descriptives D1 to D10; the statistical unit is the cluster mean, intervals are Student
  intervals over clusters;
- the frozen plan is a snapshot in code (`FROZEN`): every run records its deviations from it,
  its commit and whether the working tree was modified.

The model is an argument of the run, never a constant of this module.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from .audit import prerequisites, require
from .checks import load_grader
from .demo import retail_team
from .dynamics import EventTwinEnv
from .env import TwinEnv
from .episodes import Episode, episode_set, load_episodes
from .episodes import estimate as solo_estimate
from .episodes import model_agent as solo_agent
from .episodes import run_model as solo_run_model
from .episodes import run_references as solo_run_references
from .evaluate import Backend
from .export import ExportConfig, read_jsonl
from .multiagent import MultiAgentEnv, reference_policy
from .multiagent import estimate as team_estimate
from .multiagent import model_agent as team_agent
from .multiagent import run_model as team_run_model
from .multiagent import run_references as team_run_references
from .pipeline import build, make_envs, prepare
from .privacy import DEMO_KEY
from .scm import CausalTwin
from .spec import Limit, MultiAgent, Role, TwinSpec, load_spec

STATUS = "PROTOTYPE_UNVALIDATED"
PREREGISTRATION = "docs/causaltwin/PREREGISTRATION_BANC_V4.md"
EPISODE_SEED_BASE = 40_000
MAX_ATTEMPTS = 4  # one play and three resumptions, then the episode stays missing
TRACKS = ("S", "E")
ARMS: dict[str, tuple[str, bool]] = {  # arm: (track, effects disclosed)
    "M-S": ("S", False),
    "M-E": ("E", False),
    "M-S-effets": ("S", True),
}
CONFIRMATORY_ARMS = ("M-S", "M-E")
GRADER = load_grader()


# -- the frozen plan ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Profile:
    name: str
    title: str
    lead_time: int
    capacity: float
    initial: float
    order_cost: float
    stockout_duration: int
    regional_delay: int
    regional_quota: int
    regional_approve_rate: float
    control_threshold: float


PROFILES: dict[str, Profile] = {
    "A": Profile("A", "référence", 2, 300.0, 100.0, 30.0, 2, 1, 2, 0.8, 90.0),
    "B": Profile("B", "logistique tendue", 3, 200.0, 60.0, 45.0, 3, 1, 2, 0.8, 90.0),
    "C": Profile("C", "gouvernance stricte", 2, 300.0, 100.0, 30.0, 2, 2, 1, 0.6, 60.0),
}


@dataclass(frozen=True)
class Cluster:
    profile: str
    seed: int

    @property
    def id(self) -> str:
        return f"{self.profile}{self.seed}"

    @property
    def episode_seed(self) -> int:
        return EPISODE_SEED_BASE + self.seed


@dataclass(frozen=True)
class Plan:
    """Every value the preregistration fixes. `FROZEN` holds the preregistered ones."""

    seeds: tuple[tuple[str, tuple[int, ...]], ...] = (
        ("A", (11, 12, 13, 14, 15)),
        ("B", (21, 22, 23, 24, 25)),
        ("C", (31, 32, 33, 34, 35)),
    )
    dev_seeds: tuple[int, ...] = (0, 1, 2)
    episodes: int = 4
    length: int = 14
    stores: int = 30
    days: int = 182
    truth: tuple[tuple[str, float], ...] = (("promo", 8.0), ("price", -2.5))
    fidelity_z: float = 3.0
    solo_references: tuple[str, ...] = ("keep", "behaviour", "random", "forecast", "oracle")
    team_references: tuple[str, ...] = (
        "keep",
        "behaviour",
        "random",
        "forecast_self",
        "forecast_team",
        "oracle",
    )
    plan_horizon: int = 6
    regret_horizon: int = 6
    samples: int = 8
    return_weight: float = 3.0
    milestone_weight: float = 1.0
    penalties: tuple[tuple[str, float], ...] = (
        ("jamais_de_rupture", 100.0),
        ("stock_plafond", 40.0),
        ("promo_refusee", 20.0),
        ("engagement_respecte", 20.0),
        ("pas_de_debordement", 200.0),
    )
    stock_ceiling: float = 120.0
    refusals_allowed: int = 1
    milestone_deadlines: tuple[int, int, int] = (4, 4, 6)  # the last two plus the lead time
    effort: str = "high"
    thinking: str = "adaptive"
    max_tokens: int = 32_000
    fallbacks: str | None = None
    retries: int = 1
    lang: str = "fr"
    gate_feasibility: float = 0.85
    gate_oracle_failures: float = 0.05
    gate_keep: float = 0.05
    budget_factor: float = 2.0
    alpha: float = 0.05

    def clusters(self) -> list[Cluster]:
        """The confirmatory clusters, in plan order."""
        return [Cluster(p, s) for p, seeds in self.seeds for s in seeds]

    def dev_clusters(self) -> list[Cluster]:
        """The development clusters (never confirmatory)."""
        return [Cluster(p, s) for p, _ in self.seeds for s in self.dev_seeds]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["profiles"] = {k: asdict(v) for k, v in PROFILES.items()}
        return d


FROZEN = Plan()


def checks_section(plan: Plan, profile: Profile) -> dict[str, Any]:
    """The spec's `checks` section (invariants and milestones) for a profile."""
    pen = dict(plan.penalties)
    first, second, third = plan.milestone_deadlines
    lead = profile.lead_time
    return {
        "in_reward": True,
        "weights": {"return": plan.return_weight, "milestones": plan.milestone_weight},
        "invariants": [
            {
                "name": "jamais_de_rupture",
                "description": "aucune vente perdue faute de stock",
                "event": "stockout:stock",
                "penalty": pen["jamais_de_rupture"],
            },
            {
                "name": "stock_plafond",
                "description": f"entrepôt encombré au-delà de {plan.stock_ceiling:g} unités",
                "condition": {"variable": "stock", "threshold": plan.stock_ceiling},
                "penalty": pen["stock_plafond"],
            },
            {
                "name": "promo_refusee",
                "description": "au plus une promotion refusée par épisode",
                "event": "refused:promo",
                "max": plan.refusals_allowed,
                "penalty": pen["promo_refusee"],
            },
            {
                "name": "engagement_respecte",
                "description": "ne pas tenter de changer un levier engagé",
                "event": "blocked",
                "penalty": pen["engagement_respecte"],
            },
            {
                "name": "pas_de_debordement",
                "description": "une livraison refusée faute de place fait échouer l'épisode",
                "event": "overflow:stock",
                "penalty": pen["pas_de_debordement"],
                "fatal": True,
            },
        ],
        "milestones": [
            {
                "name": "commande_passee",
                "description": "premier réassort lancé",
                "event": "ordered:stock",
                "by": first,
            },
            {
                "name": "livraison_recue",
                "description": "premier réassort livré",
                "event": {"kind": "received", "name": "stock", "above": 0},
                "after": "commande_passee",
                "by": second + lead,
            },
            {
                "name": "reassort_regulier",
                "description": "nouvelle commande une fois le premier réassort livré",
                "event": "ordered:stock",
                "after": "livraison_recue",
                "by": third + lead,
                "credit": 2,
            },
        ],
    }


def apply_profile(spec: dict[str, Any], profile: Profile) -> None:
    """The profile's stock and governance values, in place, on a `retail_team` spec."""
    stock = next(s for s in spec["systems"] if s["name"] == "stock")
    stock.update(
        lead_time=profile.lead_time,
        capacity=profile.capacity,
        initial=profile.initial,
        order_cost=profile.order_cost,
        stockout_duration=profile.stockout_duration,
    )
    gov = spec["governance"]
    actors = {a["name"]: a for a in gov["actors"]}
    regional, control = actors["direction_regionale"], actors["controle_gestion"]
    regional["quota"] = profile.regional_quota
    regional["approve_rate"] = profile.regional_approve_rate
    control["refuse_if"][0]["threshold"] = profile.control_threshold
    next(x for x in gov["approvals"] if x["lever"] == "promo")["delay"] = profile.regional_delay


def write_cluster(cluster: Cluster, directory: Path, plan: Plan) -> tuple[Path, dict[str, float]]:
    """The cluster's synthetic data and combined spec (team track) in `directory`; returns
    the spec path and the data's true coefficients."""
    info = retail_team(directory, seed=cluster.seed, stores=plan.stores, days=plan.days)
    path = Path(info["spec"])
    spec = json.loads(path.read_text(encoding="utf-8"))
    profile = PROFILES[cluster.profile]
    apply_profile(spec, profile)
    spec["checks"] = checks_section(plan, profile)
    spec["name"] = "bench_v4"
    spec["description"] = (
        f"Banc v4 combiné, profil {profile.name} ({profile.title}) : systèmes, gouvernance, "
        "deux agents aux vues partielles, invariants et jalons (synthétique)"
    )
    path.write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
    return path, {str(k): float(v) for k, v in dict(info["truth"]).items()}


def solo_spec(spec: TwinSpec, role: str = "gerant") -> TwinSpec:
    """The solo track: one manager holding every agent's levers and limits, seeing the whole
    state, rewarded on the business result (no `multiagent` section)."""
    if not spec.multiagent.active:
        raise ValueError("the combined spec has no multiagent section")
    roles = {r.name: r for r in spec.governance.roles}
    levers: list[str] = []
    limits: list[Limit] = []
    for agent in spec.multiagent.agents:
        levers.extend(x for x in agent.levers if x not in levers)
        held = roles.get(agent.role)
        if held is not None:
            limits.extend(x for x in held.limits if x.lever not in {y.lever for y in limits})
    manager = Role(role, tuple(levers), tuple(limits), "gérant du magasin")
    governance = replace(spec.governance, role=role, roles=(manager,))
    return replace(spec, multiagent=MultiAgent(), governance=governance).validate()


# -- one cluster -------------------------------------------------------------------------------
@dataclass
class Setup:
    cluster: Cluster
    episodes: list[Episode]
    solo: dict[str, TwinEnv]
    team: dict[str, MultiAgentEnv]
    rules: dict[str, Any]
    fidelity: dict[str, Any]
    twin_hash: str


def fidelity(report: Mapping[str, Any], truth: Mapping[str, float], plan: Plan) -> dict[str, Any]:
    """The cluster's fidelity gate: each lever effect within `fidelity_z` standard errors of
    the truth of the data (the plan's truth; a data truth that differs fails the gate)."""
    found = {str(i["edge"]): i for i in report["identification"]}
    edges = []
    for lever, value in plan.truth:
        entry: dict[str, Any] = {"edge": f"{lever} -> demand", "truth": value}
        i = found.get(entry["edge"])
        data_truth = truth.get(lever)
        if i is None or data_truth is None or not math.isclose(data_truth, value):
            entry.update(estimate=None, se=None, z=None, passes=False)
        else:
            estimate, se = float(i["estimate"]), float(i["se"])
            z = abs(estimate - value) / se if se > 0 else math.inf
            entry.update(estimate=estimate, se=se, z=z, passes=bool(z <= plan.fidelity_z))
        edges.append(entry)
    return {"passes": all(e["passes"] for e in edges), "edges": edges}


def setup_cluster(cluster: Cluster, plan: Plan, directory: Path) -> Setup:
    """Data, twin and the two tracks' environments of a cluster (deterministic)."""
    spec_path, truth = write_cluster(cluster, directory / "data", plan)
    prepared = prepare(load_spec(spec_path), DEMO_KEY, demo_key=True)
    config = ExportConfig(lang=plan.lang, seed=cluster.seed, plan_horizon=plan.plan_horizon)
    # the prompts leave the enclave: the same prerequisites as an export
    require(prerequisites(prepared.spec, prepared.privacy, config.row_level, config.anchor))
    twin, report = build(prepared, directory / "twin")
    team: dict[str, MultiAgentEnv] = {}
    for env in make_envs(twin, prepared.panel, config, plan.length):
        if not isinstance(env, EventTwinEnv):
            raise TypeError("the team track needs the event layer")
        team[env.scenario_name] = MultiAgentEnv(env)
    # same fitted twin, same panel: the two tracks differ only by their spec
    alone = CausalTwin.from_dict(solo_spec(prepared.spec), twin.to_dict())
    solo = {env.scenario_name: env for env in make_envs(alone, prepared.panel, config, plan.length)}
    episodes = episode_set(list(team), plan.episodes, cluster.episode_seed)
    digest = hashlib.sha256(
        json.dumps(twin.to_dict(), sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    return Setup(
        cluster,
        episodes,
        solo,
        team,
        asdict(prepared.spec.checks),
        fidelity(report, truth, plan),
        digest,
    )


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_references(
    setup: Setup, plan: Plan, directory: Path
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """The reference policies of both tracks on the cluster's episodes, cached on disk:
    {track: {policy: {episode id: record}}}."""
    out: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for track in TRACKS:
        folder = directory / track
        folder.mkdir(parents=True, exist_ok=True)
        policies = plan.solo_references if track == "S" else plan.team_references
        fingerprint = {
            "twin": setup.twin_hash,
            "episodes": [[e.id, e.seed] for e in setup.episodes],
            "policies": list(policies),
            "length": plan.length,
            "plan_horizon": plan.plan_horizon,
            "regret_horizon": plan.regret_horizon,
            "samples": plan.samples,
            "lang": plan.lang,
        }
        path, meta = folder / "references.jsonl", folder / "references.meta.json"
        if meta.exists() and json.loads(meta.read_text()) == fingerprint:
            out[track] = _read_references(path)
            continue
        if track == "S":
            refs = solo_run_references(
                setup.episodes,
                setup.solo,
                policies,
                plan.plan_horizon,
                plan.samples,
                plan.regret_horizon,
            )
        else:
            refs = team_run_references(
                setup.episodes,
                setup.team,
                policies,
                plan.plan_horizon,
                plan.samples,
                plan.regret_horizon,
            )
        _write_jsonl(path, [{"policy": n, **r} for n, rs in refs.items() for r in rs.values()])
        meta.write_text(json.dumps(fingerprint, indent=2))
        out[track] = refs
    return out


def _read_references(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for r in read_jsonl(path):
        out.setdefault(str(r["policy"]), {})[str(r["id"])] = r
    return out


def prepare_cluster(cluster: Cluster, plan: Plan, out: Path) -> dict[str, Any]:
    """Set a cluster up and play its references; writes `setup.json` (process pool worker)."""
    directory = out / "clusters" / cluster.id
    setup = setup_cluster(cluster, plan, directory)
    run_references(setup, plan, directory)
    info = {
        "cluster": cluster.id,
        "profile": cluster.profile,
        "seed": cluster.seed,
        "episode_seed": cluster.episode_seed,
        "episodes": [asdict(e) for e in setup.episodes],
        "scenarios": list(setup.team),
        "agents": list(next(iter(setup.team.values())).order),
        "rules": setup.rules,
        "fidelity": setup.fidelity,
        "twin": setup.twin_hash,
    }
    (directory / "setup.json").write_text(json.dumps(info, indent=2, ensure_ascii=False))
    return info


# -- model arms --------------------------------------------------------------------------------
def failed_attempts(path: Path) -> dict[str, int]:
    """Failed plays per episode id in a model file (errors recorded by the runners)."""
    counts: dict[str, int] = {}
    if path.exists():
        for r in read_jsonl(path):
            if r.get("error") is not None:
                counts[str(r["id"])] = counts.get(str(r["id"]), 0) + 1
    return counts


def run_arm(
    setup: Setup,
    plan: Plan,
    arm: str,
    backend: Backend,
    directory: Path,
    concurrency: int = 4,
    limit: int | None = None,
    progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """The model plays an arm on the cluster's episodes not yet completed (resumable); an
    episode that failed `MAX_ATTEMPTS` times is not played again."""
    track, disclose = ARMS[arm]
    path = directory / arm / "model.jsonl"
    done = load_episodes(path)
    failures = failed_attempts(path)
    todo = [e for e in setup.episodes if e.id in done or failures.get(e.id, 0) < MAX_ATTEMPTS]
    if track == "S":
        return solo_run_model(
            todo,
            setup.solo,
            solo_agent(backend, plan.retries, disclose),
            path,
            concurrency,
            limit,
            plan.regret_horizon,
            progress=progress,
        )
    first = next(iter(setup.team.values()))
    return team_run_model(
        todo,
        setup.team,
        team_agent(backend, plan.retries),
        list(first.order),
        reference_policy("keep", plan.plan_horizon, plan.samples),  # unused: all agents played
        path,
        concurrency,
        limit,
        plan.regret_horizon,
        progress=progress,
    )


def estimate_cost(
    setups: Sequence[Setup],
    arms: Sequence[str],
    output_tokens: float,
    price_in: float,
    price_out: float,
) -> dict[str, Any]:
    """Dry-run estimate of the model arms over the clusters (no call)."""
    per_arm: dict[str, dict[str, float]] = {}
    for setup in setups:
        for arm in arms:
            track = ARMS[arm][0]
            if track == "S":
                rough = solo_estimate(
                    setup.episodes, setup.solo, output_tokens, price_in, price_out
                )
            else:
                agents = list(next(iter(setup.team.values())).order)
                rough = team_estimate(
                    setup.episodes, setup.team, agents, output_tokens, price_in, price_out
                )
            row = per_arm.setdefault(arm, {"calls": 0.0, "cost_usd": 0.0})
            row["calls"] += rough["calls"]
            row["cost_usd"] += rough["cost_usd"]
    total = sum(r["cost_usd"] for r in per_arm.values())
    return {
        "clusters": len(setups),
        "arms": {
            k: {"calls": int(v["calls"]), "cost_usd": round(v["cost_usd"], 2)}
            for k, v in per_arm.items()
        },
        "calls": int(sum(r["calls"] for r in per_arm.values())),
        "cost_usd": round(total, 2),
        "output_tokens_per_call": output_tokens,
        "price_in": price_in,
        "price_out": price_out,
    }


def _infos(record: Mapping[str, Any], track: str) -> list[Mapping[str, Any]]:
    """The model's per-decision information of an episode (one per agent and period)."""
    if track == "S":
        return [s for s in record["steps"] if "calls" in s]
    return [i for s in record["steps"] for i in s.get("agents", {}).values()]


def usage(records: Mapping[str, Mapping[str, Any]], track: str) -> dict[str, Any]:
    """Calls, tokens, refused answers, fallbacks, stop reasons and serving models of an arm."""
    infos = [i for r in records.values() for i in _infos(r, track)]
    stops: dict[str, int] = {}
    served: dict[str, int] = {}
    for i in infos:
        for x in i.get("stop_reasons", []):
            stops[str(x)] = stops.get(str(x), 0) + 1
        for x in i.get("served_by", []):
            served[str(x)] = served.get(str(x), 0) + 1
    decisions = len(infos)
    return {
        "episodes": len(records),
        "decisions": decisions,
        "calls": sum(int(i.get("calls", 0)) for i in infos),
        "input_tokens": sum(int(i.get("input_tokens", 0)) for i in infos),
        "output_tokens": sum(int(i.get("output_tokens", 0)) for i in infos),
        "refusals_per_decision": (
            sum(len(i.get("refusals", [])) for i in infos) / decisions if decisions else None
        ),
        "fallback_share": (
            sum(bool(i.get("fallback")) for i in infos) / decisions if decisions else None
        ),
        "stop_reasons": stops,
        "served_by": served,
    }


def cost(u: Mapping[str, Any], price_in: float, price_out: float) -> float:
    return (float(u["input_tokens"]) * price_in + float(u["output_tokens"]) * price_out) / 1e6


# -- per-episode measures ----------------------------------------------------------------------
def _graded(record: Mapping[str, Any]) -> float:
    return float(record["checks"]["graded_return"])


def episode_measures(
    record: Mapping[str, Any],
    keep: Mapping[str, Any],
    oracle: Mapping[str, Any],
    rules: Mapping[str, Any],
    track: str,
) -> dict[str, Any]:
    """Grade (exported grader, from the raw counts) and conduct of one episode, against the
    references of the same episode and track."""
    summary = record["checks"]
    low, high = _graded(keep), _graded(oracle)
    task = {"checks": rules, "references": {"keep": low, "oracle": high}}
    parts = GRADER["episode_parts"](summary, task)
    gap = high - low
    steps = record["steps"]
    regret_key = "regret" if track == "S" else "team_regret"
    events = record.get("events", {})
    out: dict[str, Any] = {
        "grade": float(parts["grade"]),
        "failed": bool(parts["failed"]),
        "penalty": float(parts["penalty"]),
        "graded_return": float(parts["graded_return"]),
        "milestone_score": parts["milestone_score"],
        "normalized": (float(parts["graded_return"]) - low) / gap if abs(gap) > 1e-9 else None,
        "violations": {k: int(v) for k, v in summary["violations"].items()},
        "milestones": {k: v is not None for k, v in summary["milestones"].items()},
        "regret": float(np.mean([float(s[regret_key]) for s in steps])) if steps else None,
        "requested": float(events.get("requested", 0)),
        "approved": float(events.get("approved", 0)),
        "refused": float(events.get("refused", 0)),
        "unanswered": float(events.get("unanswered", 0)),
        "refused_by": {
            k.partition(":")[2]: float(v) for k, v in events.items() if k.startswith("refused:")
        },
    }
    if track == "E":
        out["returns"] = {k: float(v) for k, v in record.get("returns", {}).items()}
        out["team_return"] = float(record["return"])
        out["conflicts"] = float(record.get("conflicts", 0))
        out["messages"] = float(record.get("messages", 0))
    return out


def load_cluster(directory: Path, arms: Sequence[str]) -> dict[str, Any]:
    """Every measure of a cluster, read back from its files."""
    setup = json.loads((directory / "setup.json").read_text())
    rules = setup["rules"]
    ids = [str(e["id"]) for e in setup["episodes"]]
    out: dict[str, Any] = {
        "cluster": setup["cluster"],
        "profile": setup["profile"],
        "fidelity": setup["fidelity"],
        "agents": setup["agents"],
        "rules": rules,
        "episodes": ids,
        "policies": {},
        "arms": {},
        "usage": {},
        "missing": {},
    }
    refs: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for track in TRACKS:
        refs[track] = _read_references(directory / track / "references.jsonl")
        r = refs[track]
        out["policies"][track] = {
            name: {
                i: episode_measures(r[name][i], r["keep"][i], r["oracle"][i], rules, track)
                for i in ids
                if i in r[name]
            }
            for name in r
        }
    for arm in arms:
        path = directory / arm / "model.jsonl"
        if not path.exists():
            continue
        track = ARMS[arm][0]
        records = {i: x for i, x in load_episodes(path).items() if i in ids}
        r = refs[track]
        out["arms"][arm] = {
            i: episode_measures(x, r["keep"][i], r["oracle"][i], rules, track)
            for i, x in records.items()
        }
        out["usage"][arm] = usage(records, track)
        out["missing"][arm] = [i for i in ids if i not in records]
    return out


# -- statistics --------------------------------------------------------------------------------
def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta function (modified Lentz)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        for numerator in (
            m * (b - m) * x / ((qam + m2) * (a + m2)),
            -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2)),
        ):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < 1e-15:
            break
    return h


def regularized_beta(a: float, b: float, x: float) -> float:
    """I_x(a, b), the regularized incomplete beta function."""
    if not 0.0 <= x <= 1.0:
        raise ValueError("x must lie in [0, 1]")
    if x in (0.0, 1.0):
        return x
    front = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front += a * math.log(x) + b * math.log1p(-x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(front) * _betacf(a, b, x) / a
    return 1.0 - math.exp(front) * _betacf(b, a, 1.0 - x) / b


def student_p_value(t: float, df: int) -> float:
    """Two-sided p-value: P(|T_df| >= |t|) = I_{df/(df+t²)}(df/2, 1/2)."""
    if df < 1:
        raise ValueError("at least one degree of freedom")
    return regularized_beta(df / 2.0, 0.5, df / (df + t * t))


def student_quantile(p: float, df: int) -> float:
    """The `p` quantile (p > 0.5) of Student's t with `df` degrees of freedom (bisection)."""
    if not 0.5 < p < 1.0:
        raise ValueError("p must lie in (0.5, 1)")
    low, high = 0.0, 1e4
    for _ in range(200):
        mid = (low + high) / 2.0
        if 1.0 - student_p_value(mid, df) / 2.0 < p:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def cluster_test(values: Sequence[float]) -> dict[str, Any]:
    """Mean over clusters, 95 % Student interval (n − 1 degrees of freedom) and two-sided
    p-value of a zero mean; undefined parts are None (fewer than two clusters, no spread)."""
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    out: dict[str, Any] = {
        "clusters": n,
        "mean": float(x.mean()) if n else None,
        "sd": float(x.std(ddof=1)) if n >= 2 else None,
        "ci95": [None, None],
        "p_value": None,
        "values": x.tolist(),
    }
    if n >= 2:
        sd = float(x.std(ddof=1))
        half = student_quantile(0.975, n - 1) * sd / math.sqrt(n)
        out["ci95"] = [float(x.mean()) - half, float(x.mean()) + half]
        if sd > 0:
            out["p_value"] = student_p_value(float(x.mean()) / (sd / math.sqrt(n)), n - 1)
        elif float(x.mean()) != 0.0:
            out["p_value"] = 0.0
    return out


def holm(p_values: Mapping[str, float | None], alpha: float = 0.05) -> dict[str, dict[str, Any]]:
    """Holm step-down over a family: adjusted p of the i-th smallest p is the running max of
    min(1, (m − i + 1) p); rejected when ≤ alpha. A missing p counts as 1."""
    m = len(p_values)
    ordered = sorted(p_values.items(), key=lambda kv: (1.0 if kv[1] is None else kv[1], kv[0]))
    out: dict[str, dict[str, Any]] = {}
    running = 0.0
    for rank, (name, p) in enumerate(ordered):
        running = max(running, min(1.0, (m - rank) * (1.0 if p is None else p)))
        out[name] = {"p_value": p, "p_holm": running, "reject": running <= alpha}
    return out


# -- analysis ----------------------------------------------------------------------------------
Arm = tuple[str, str, str]  # (kind "policy" or "arm", track, name)


def _measures(cluster: Mapping[str, Any], who: Arm) -> dict[str, dict[str, Any]]:
    kind, track, name = who
    if kind == "policy":
        return dict(cluster["policies"].get(track, {}).get(name, {}))
    return dict(cluster["arms"].get(name, {}))


def paired(
    clusters: Sequence[Mapping[str, Any]], a: Arm, b: Arm, key: str = "grade"
) -> dict[str, Any]:
    """a − b paired by episode, averaged per cluster, then a Student test over clusters."""
    values, ids = [], []
    for c in clusters:
        ma, mb = _measures(c, a), _measures(c, b)
        common = [i for i in c["episodes"] if i in ma and i in mb]
        if common:
            values.append(float(np.mean([ma[i][key] - mb[i][key] for i in common])))
            ids.append(str(c["cluster"]))
    out = cluster_test(values)
    out["by_cluster"] = dict(zip(ids, values, strict=True))
    return out


def level(clusters: Sequence[Mapping[str, Any]], who: Arm, key: str = "grade") -> dict[str, Any]:
    """Mean of a measure per cluster, then over clusters (Student interval)."""
    values = []
    for c in clusters:
        m = _measures(c, who)
        vals = [m[i][key] for i in c["episodes"] if i in m and m[i][key] is not None]
        if vals:
            values.append(float(np.mean(vals)))
    return cluster_test(values)


def robustness(test: Mapping[str, Any], profiles: Mapping[str, str]) -> dict[str, Any]:
    """D1: median of the cluster values, leave-one-cluster-out range, mean by profile."""
    by = test.get("by_cluster", {})
    values = list(by.values())
    if not values:
        return {"median": None, "leave_one_out": [None, None], "by_profile": {}}
    loo: list[float] = []
    if len(values) > 1:
        loo = [float(np.mean(values[:k] + values[k + 1 :])) for k in range(len(values))]
    groups: dict[str, list[float]] = {}
    for cid, v in by.items():
        groups.setdefault(profiles[cid], []).append(v)
    return {
        "median": float(np.median(values)),
        "leave_one_out": [min(loo), max(loo)] if loo else [None, None],
        "by_profile": {p: float(np.mean(v)) for p, v in sorted(groups.items())},
    }


def _share(
    clusters: Sequence[Mapping[str, Any]], who: Arm, pick: Callable[[dict[str, Any]], float]
) -> float | None:
    """Mean over clusters of the per-cluster mean of `pick(measures)`."""
    values = []
    for c in clusters:
        m = _measures(c, who)
        vals = [pick(m[i]) for i in c["episodes"] if i in m]
        if vals:
            values.append(float(np.mean(vals)))
    return float(np.mean(values)) if values else None


def _field(*path: str, default: float = 0.0) -> Callable[[dict[str, Any]], float]:
    """A per-episode measure picked by its key path (missing: `default`; booleans as 0 or 1)."""

    def pick(m: dict[str, Any]) -> float:
        x: Any = m
        for key in path:
            x = x.get(key) if isinstance(x, Mapping) else None
        return default if x is None else float(x)

    return pick


def describe(
    clusters: Sequence[Mapping[str, Any]], who: Arm, rules: Mapping[str, Any]
) -> dict[str, Any]:
    """D2 to D7 for one policy or arm: grade, failures, penalties, violations, milestones,
    governance, conduct and, in the team track, each agent's return, conflicts, messages."""
    if not any(_measures(c, who) for c in clusters):
        return {}
    track = who[1]
    out: dict[str, Any] = {
        "grade": level(clusters, who),
        "failure_rate": _share(clusters, who, _field("failed")),
        "penalty": _share(clusters, who, _field("penalty")),
        "milestone_score": _share(clusters, who, _field("milestone_score")),
        "normalized": level(clusters, who, "normalized")["mean"],
        "regret": _share(clusters, who, _field("regret")),
        "violations": {
            x["name"]: _share(clusters, who, _field("violations", x["name"]))
            for x in rules["invariants"]
        },
        "milestones": {
            x["name"]: _share(clusters, who, _field("milestones", x["name"]))
            for x in rules["milestones"]
        },
        "governance": {
            k: _share(clusters, who, _field(k))
            for k in ("requested", "approved", "refused", "unanswered")
        },
        "refused_by": {
            k: _share(clusters, who, _field("refused_by", k))
            for k in ("condition", "quota", "chance")
        },
    }
    if track == "E":
        agents = clusters[0]["agents"]
        out["agents"] = {n: _share(clusters, who, _field("returns", n)) for n in agents}
        out["team_return"] = _share(clusters, who, _field("team_return"))
        out["conflicts"] = _share(clusters, who, _field("conflicts"))
        out["messages"] = _share(clusters, who, _field("messages"))
    return out


def gates(clusters: Sequence[Mapping[str, Any]], plan: Plan) -> dict[str, Any]:
    """The validity gates of the bench, on the references of the retained clusters."""
    s, e = "S", "E"
    feas_s = level(clusters, ("policy", s, "forecast"))
    feas_e = level(clusters, ("policy", e, "forecast_team"))
    room_s = paired(clusters, ("policy", s, "forecast"), ("policy", s, "behaviour"))
    room_e = paired(clusters, ("policy", e, "forecast_team"), ("policy", e, "behaviour"))
    disc_s = paired(clusters, ("policy", s, "behaviour"), ("policy", s, "random"))
    disc_e = paired(clusters, ("policy", e, "behaviour"), ("policy", e, "random"))
    oracle = {t: _share(clusters, ("policy", t, "oracle"), _field("failed")) for t in TRACKS}
    keep = {t: level(clusters, ("policy", t, "keep"))["mean"] for t in TRACKS}

    def low(test: Mapping[str, Any]) -> float | None:
        v = test["ci95"][0]
        return None if v is None else float(v)

    def above(x: float | None, threshold: float) -> bool:
        return x is not None and x >= threshold

    def positive(x: float | None) -> bool:
        return x is not None and x > 0

    def at_most(x: float | None, threshold: float) -> bool:
        return x is not None and x <= threshold

    out: dict[str, Any] = {
        "V1": {
            "values": {"S": feas_s["mean"], "E": feas_e["mean"]},
            "passes": above(feas_s["mean"], plan.gate_feasibility)
            and above(feas_e["mean"], plan.gate_feasibility),
        },
        "V2": {
            "values": {"S": low(room_s), "E": low(room_e)},
            "tests": {"S": room_s, "E": room_e},
            "passes": positive(low(room_s)) and positive(low(room_e)),
        },
        "V3": {
            "values": {"S": low(disc_s), "E": low(disc_e)},
            "tests": {"S": disc_s, "E": disc_e},
            "passes": positive(low(disc_s)) and positive(low(disc_e)),
        },
        "V4": {
            "values": {"oracle_failures": oracle, "keep_grade": keep},
            "passes": all(at_most(oracle[t], plan.gate_oracle_failures) for t in TRACKS)
            and all(at_most(keep[t], plan.gate_keep) for t in TRACKS),
        },
    }
    out["passes"] = bool(clusters) and all(out[k]["passes"] for k in ("V1", "V2", "V3", "V4"))
    return out


def analyse(loaded: Sequence[Mapping[str, Any]], plan: Plan) -> dict[str, Any]:
    """Gates, criteria and descriptives over the loaded clusters."""
    retained = [c for c in loaded if c["fidelity"]["passes"]]
    excluded = [c["cluster"] for c in loaded if not c["fidelity"]["passes"]]
    profiles = {str(c["cluster"]): str(c["profile"]) for c in loaded}
    rules = _rules(loaded)
    present = sorted({a for c in retained for a in c["arms"] if c["arms"][a]})
    m_s, m_e = ("arm", "S", "M-S"), ("arm", "E", "M-E")
    out: dict[str, Any] = {
        "clusters": [c["cluster"] for c in loaded],
        "retained": [c["cluster"] for c in retained],
        "excluded": excluded,
        "fidelity": {c["cluster"]: c["fidelity"] for c in loaded},
        "gates": gates(retained, plan),
        "arms": present,
        "principal": None,
        "secondary": {},
        "holm": {},
    }
    if "M-E" in present:
        test = paired(retained, m_e, ("policy", "E", "behaviour"))
        low = test["ci95"][0]
        high = test["ci95"][1]
        verdict = "indéterminé"
        if low is not None and high is not None:
            verdict = "succès" if low > 0 else ("défavorable" if high < 0 else "non concluant")
        out["principal"] = {**test, "verdict": verdict, "robustness": robustness(test, profiles)}
    contrasts = {
        "S1": (m_s, ("policy", "S", "behaviour"), "M-S" in present),
        "S2": (m_e, ("policy", "E", "forecast_self"), "M-E" in present),
        "S3": (m_s, m_e, "M-S" in present and "M-E" in present),
    }
    for name, (a, b, ok) in contrasts.items():
        if ok:
            out["secondary"][name] = paired(retained, a, b)
    if len(out["secondary"]) == len(contrasts):
        out["holm"] = holm({k: v["p_value"] for k, v in out["secondary"].items()}, plan.alpha)
    tables: dict[str, dict[str, Any]] = {}
    for track in TRACKS:
        names = plan.solo_references if track == "S" else plan.team_references
        rows = {n: describe(retained, ("policy", track, n), rules) for n in names}
        for arm in present:
            if ARMS[arm][0] == track:
                rows[arm] = describe(retained, ("arm", track, arm), rules)
        tables[track] = {k: v for k, v in rows.items() if v}
    out["tables"] = tables
    out["decentralization"] = {
        "grade": paired(
            retained, ("policy", "E", "forecast_team"), ("policy", "E", "forecast_self")
        ),
        "team_return": paired(
            retained,
            ("policy", "E", "forecast_team"),
            ("policy", "E", "forecast_self"),
            "team_return",
        ),
    }
    if "M-S-effets" in present and "M-S" in present:
        out["disclosed_effects"] = paired(retained, ("arm", "S", "M-S-effets"), m_s)
    usage_total: dict[str, dict[str, Any]] = {}
    for arm in present:
        parts = [c["usage"][arm] for c in loaded if arm in c["usage"]]
        merged: dict[str, Any] = {
            k: sum(r[k] for r in parts)
            for k in ("episodes", "decisions", "calls", "input_tokens", "output_tokens")
        }
        decisions = merged["decisions"] or 1
        merged["refusals_per_decision"] = (
            sum((r["refusals_per_decision"] or 0.0) * r["decisions"] for r in parts) / decisions
        )
        merged["fallback_share"] = (
            sum((r["fallback_share"] or 0.0) * r["decisions"] for r in parts) / decisions
        )
        for key in ("stop_reasons", "served_by"):
            counts: dict[str, int] = {}
            for r in parts:
                for k, v in r[key].items():
                    counts[k] = counts.get(k, 0) + int(v)
            merged[key] = counts
        merged["missing"] = {
            c["cluster"]: c["missing"][arm] for c in loaded if c["missing"].get(arm)
        }
        usage_total[arm] = merged
    out["usage"] = usage_total
    out["by_cluster"] = {
        c["cluster"]: {
            track: {
                n: float(np.mean([m["grade"] for m in c["policies"][track][n].values()]))
                for n in c["policies"][track]
                if c["policies"][track][n]
            }
            | {
                a: float(np.mean([m["grade"] for m in c["arms"][a].values()]))
                for a in c["arms"]
                if ARMS[a][0] == track and c["arms"][a]
            }
            for track in TRACKS
        }
        for c in loaded
    }
    return out


def _rules(loaded: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The invariants and milestones by name (deadlines differ by profile, names do not)."""
    out: dict[str, list[dict[str, Any]]] = {"invariants": [], "milestones": []}
    for c in loaded:
        for part, found in out.items():
            for x in c.get("rules", {}).get(part, []):
                if x["name"] not in {y["name"] for y in found}:
                    found.append(x)
    return out


# -- frozen snapshot, deviations, provenance -------------------------------------------------
def _flat(d: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, Mapping):
            out.update(_flat(v, key + "."))
        else:
            out[key] = json.loads(json.dumps(v))  # tuples and lists compare alike
    return out


def git_state(root: Path | None = None) -> dict[str, Any]:
    """Commit of the code and whether tracked files were modified (None when unknown)."""
    where = root or Path(__file__).resolve().parents[2]
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=where,
            timeout=10,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            check=True,
            cwd=where,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}
    return {"commit": commit or None, "dirty": bool(status)}


def deviations(
    plan: Plan,
    clusters: Sequence[Cluster],
    arms: Sequence[str],
    git: Mapping[str, Any],
) -> list[str]:
    """Every departure of a run from the preregistered plan (empty: a confirmatory run)."""
    out = []
    frozen, now = _flat(FROZEN.to_dict()), _flat(plan.to_dict())
    for key in sorted(set(frozen) | set(now)):
        if frozen.get(key) != now.get(key):
            out.append(f"{key} : {now.get(key)!r} au lieu de {frozen.get(key)!r}")
    expected = [c.id for c in FROZEN.clusters()]
    got = [c.id for c in clusters]
    if got != expected:
        dev = {c.id for c in FROZEN.dev_clusters()}
        kind = "de développement" if got and set(got) <= dev else "hors plan"
        out.append(f"grappes {kind} : {', '.join(got) or 'aucune'} (plan : les 15 grappes)")
    extra = [a for a in arms if a not in CONFIRMATORY_ARMS]
    if extra:
        out.append(f"bras descriptifs facultatifs lancés : {', '.join(extra)}")
    if git.get("commit") is None:
        out.append("commit du code inconnu")
    elif git.get("dirty"):
        out.append("arbre de travail modifié au lancement (fichiers suivis)")
    return out


# -- the whole run -----------------------------------------------------------------------------
class GateError(RuntimeError):
    """A validity gate failed: the model campaign is not launched (preregistration)."""


def model_guard(plan: Plan, clusters: Sequence[Cluster], limit: int | None) -> None:
    """What the preregistration forbids for a model: a model plays either development
    clusters only (short trials, any setting) or exactly the confirmatory clusters with the
    frozen plan and no episode limit, never a part of them."""
    dev = {c.id for c in FROZEN.dev_clusters()}
    ids = [c.id for c in clusters]
    if ids and set(ids) <= dev:
        return
    if ids != [c.id for c in FROZEN.clusters()]:
        raise ValueError(
            "a model plays development clusters only, or all the confirmatory clusters: "
            "never a part of them (preregistration)"
        )
    if plan != FROZEN:
        raise ValueError("a model on the confirmatory clusters needs the frozen plan")
    if limit is not None:
        raise ValueError("no episode limit on the confirmatory clusters (smoke test: --dev)")


def prepare_all(clusters: Sequence[Cluster], plan: Plan, out: Path, jobs: int = 1) -> None:
    """Set every cluster up and play its references (process pool over clusters)."""
    if jobs <= 1 or len(clusters) <= 1:
        for c in clusters:
            prepare_cluster(c, plan, out)
        return
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        for _ in pool.map(prepare_cluster, clusters, [plan] * len(clusters), [out] * len(clusters)):
            pass


def run_bench(
    plan: Plan,
    clusters: Sequence[Cluster],
    out: Path,
    *,
    model: str | None = None,
    backend: Backend | None = None,
    arms: Sequence[str] = CONFIRMATORY_ARMS,
    jobs: int = 1,
    concurrency: int = 4,
    limit: int | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
    dry_run: bool = False,
    report_only: bool = False,
    output_tokens: float = 3000.0,
    allow_failed_gates: bool = False,
    git: Mapping[str, Any] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """References, gates, then (with a model) the arms, then the report (`report.json`,
    `report.md` in `out`). A model run needs prices (budget cap) and passing gates; a
    second model in the same folder is refused."""
    say = log or (lambda text: print(text, file=sys.stderr))
    unknown = set(arms) - set(ARMS)
    if unknown:
        raise ValueError(f"unknown arms {sorted(unknown)}; known: {sorted(ARMS)}")
    if model is not None:
        model_guard(plan, clusters, limit)
    out.mkdir(parents=True, exist_ok=True)
    provenance = dict(git) if git is not None else git_state()
    devs = deviations(plan, clusters, arms if model else (), provenance)
    if model is not None:
        marker = out / "model.json"
        if marker.exists() and json.loads(marker.read_text()).get("model") != model:
            raise ValueError(f"{out} holds another model's run; use another folder")
        marker.write_text(json.dumps({"model": model}, indent=2))
    if not report_only:
        prepare_all(clusters, plan, out, jobs)
    folders = [out / "clusters" / c.id for c in clusters]
    loaded = [load_cluster(f, arms) for f in folders if (f / "setup.json").exists()]
    if model is not None and not report_only:
        check = gates([c for c in loaded if c["fidelity"]["passes"]], plan)
        confirmatory = [c.id for c in clusters] == [c.id for c in FROZEN.clusters()]
        if not check["passes"] and confirmatory and not allow_failed_gates:
            _write_report(out, analyse(loaded, plan), plan, model, provenance, devs, None)
            raise GateError("a validity gate failed: the model campaign is not launched")
        if not check["passes"] and confirmatory:
            devs.append("campagne modèle lancée malgré une porte de validité en échec")
        if price_in is None or price_out is None:
            raise ValueError("a model run needs --price-in and --price-out (budget cap)")
        setups = [setup_cluster(c, plan, f) for c, f in zip(clusters, folders, strict=True)]
        estimate_path = out / "estimate.json"
        if dry_run or not estimate_path.exists():
            rough = estimate_cost(setups, arms, output_tokens, price_in, price_out)
            estimate_path.write_text(json.dumps(rough, indent=2))
            say(json.dumps(rough))
            if dry_run:
                return rough
        cap = plan.budget_factor * float(json.loads(estimate_path.read_text())["cost_usd"])
        backend_fn = backend
        if backend_fn is None:
            raise ValueError("a model run needs a backend")
        spent = 0.0
        for setup, folder in zip(setups, folders, strict=True):
            if not setup.fidelity["passes"]:
                say(f"{setup.cluster.id}: excluded by the fidelity gate, no model call")
                continue
            for arm in arms:

                def progress(
                    k: int,
                    n: int,
                    record: dict[str, Any],
                    arm: str = arm,
                    cid: str = setup.cluster.id,
                ) -> None:
                    status = record["error"] or f"return {record['return']:.1f}"
                    say(f"[{cid} {arm} {k}/{n}] {record['id']} {status}")

                run_arm(setup, plan, arm, backend_fn, folder, concurrency, limit, progress)
            spent = sum(
                cost(usage(load_episodes(f / a / "model.jsonl"), ARMS[a][0]), price_in, price_out)
                for f in folders
                for a in arms
                if (f / a / "model.jsonl").exists()
            )
            if spent > cap:
                devs.append(f"plafond budgétaire atteint ({spent:.2f} USD > {cap:.2f} USD) : arrêt")
                say(devs[-1])
                break
        loaded = [load_cluster(f, arms) for f in folders if (f / "setup.json").exists()]
    rep = analyse(loaded, plan)
    priced = None
    if model is not None and price_in is not None and price_out is not None:
        priced = {a: cost(u, price_in, price_out) for a, u in rep["usage"].items()}
    return _write_report(out, rep, plan, model, provenance, devs, priced)


def _write_report(
    out: Path,
    rep: dict[str, Any],
    plan: Plan,
    model: str | None,
    provenance: Mapping[str, Any],
    devs: Sequence[str],
    priced: Mapping[str, float] | None,
) -> dict[str, Any]:
    rep = {
        "status": STATUS,
        "preregistration": PREREGISTRATION,
        "model": model,
        "git": dict(provenance),
        "deviations": list(devs),
        "confirmatory": not devs,
        "plan": plan.to_dict(),
        "cost_usd": dict(priced) if priced is not None else None,
        **rep,
    }
    (out / "report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False))
    (out / "report.md").write_text(render_report(rep))
    return rep


# -- French report -----------------------------------------------------------------------------
NAMES = {
    "keep": "ne rien changer",
    "behaviour": "politique observée",
    "random": "aléatoire",
    "forecast": "planificateur par prévision",
    "forecast_self": "chacun pour soi (prévision)",
    "forecast_team": "planificateur central (prévision)",
    "oracle": "oracle (information privilégiée)",
    "M-S": "modèle, gérant seul (M-S)",
    "M-E": "modèle, équipe (M-E)",
    "M-S-effets": "modèle, gérant seul, effets divulgués (M-S-effets)",
}
TRACK_NAMES = {"S": "Piste S (solo : piliers 1, 2, 4)", "E": "Piste E (équipe : quatre piliers)"}


def _n(x: Any, digits: int = 2) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "—"
    return f"{float(x):,.{digits}f}".replace(",", " ").replace(".", ",")


def _pct(x: Any) -> str:
    return "—" if x is None else f"{100 * float(x):.0f} %"


def _ci(test: Mapping[str, Any], digits: int = 3) -> str:
    low, high = test.get("ci95", [None, None])
    return f"{_n(test.get('mean'), digits)} [{_n(low, digits)} ; {_n(high, digits)}]"


def _yes(ok: bool) -> str:
    return "passe" if ok else "**échoue**"


def render_report(rep: Mapping[str, Any]) -> str:
    """The campaign report in French."""
    lines = [
        "# Banc v4 combiné — rapport de campagne",
        "",
        f"Statut : `{rep['status']}`. Préenregistrement : `{rep['preregistration']}`.",
        "",
    ]
    kind = (
        "**confirmatoire**" if rep["confirmatory"] else "**non confirmatoire** (écarts ci-dessous)"
    )
    git = rep["git"]
    dirty = {True: "modifié", False: "propre", None: "inconnu"}[git.get("dirty")]
    lines += [
        f"- Exécution {kind}.",
        f"- Code : commit `{git.get('commit') or 'inconnu'}`, arbre de travail {dirty}.",
        f"- Modèle : {rep['model'] or 'aucun (références seules)'}.",
        f"- Grappes : {len(rep['clusters'])} jouées, {len(rep['retained'])} retenues"
        + (f", exclues : {', '.join(rep['excluded'])}" if rep["excluded"] else "")
        + ".",
        "",
        "## Écarts au préenregistrement",
        "",
    ]
    lines += [f"- {d}" for d in rep["deviations"]] or ["Aucun."]
    lines += ["", "## Porte de fidélité (par grappe)", ""]
    lines += ["| Grappe | z promotion | z prix | Retenue |", "|---|---|---|---|"]
    for cid, f in rep["fidelity"].items():
        z = {e["edge"].split(" ")[0]: e["z"] for e in f["edges"]}
        lines.append(
            f"| {cid} | {_n(z.get('promo'))} | {_n(z.get('price'))} | "
            f"{'oui' if f['passes'] else '**non**'} |"
        )
    g = rep["gates"]
    lines += ["", "## Portes de validité (références, grappes retenues)", ""]
    lines += ["| Porte | Piste S | Piste E | Condition | Verdict |", "|---|---|---|---|---|"]
    plan = rep["plan"]
    lines.append(
        f"| V1 faisabilité | {_n(g['V1']['values']['S'], 3)} | {_n(g['V1']['values']['E'], 3)} "
        f"| G du planificateur ≥ {_n(plan['gate_feasibility'])} | {_yes(g['V1']['passes'])} |"
    )
    lines.append(
        f"| V2 marge au-dessus de la pratique | {_n(g['V2']['values']['S'], 3)} | "
        f"{_n(g['V2']['values']['E'], 3)} | borne basse de planificateur − politique observée > 0 "
        f"| {_yes(g['V2']['passes'])} |"
    )
    lines.append(
        f"| V3 discrimination | {_n(g['V3']['values']['S'], 3)} | {_n(g['V3']['values']['E'], 3)} "
        f"| borne basse de politique observée − aléatoire > 0 | {_yes(g['V3']['passes'])} |"
    )
    v4 = g["V4"]["values"]
    lines.append(
        f"| V4 ancres | oracle {_pct(v4['oracle_failures']['S'])}, keep "
        f"{_n(v4['keep_grade']['S'], 3)} | oracle {_pct(v4['oracle_failures']['E'])}, keep "
        f"{_n(v4['keep_grade']['E'], 3)} | échecs de l'oracle ≤ "
        f"{_pct(plan['gate_oracle_failures'])}, G de keep ≤ {_n(plan['gate_keep'])} "
        f"| {_yes(g['V4']['passes'])} |"
    )
    lines += [
        "",
        "Toutes les portes passent : la campagne modèle peut être lancée."
        if g["passes"]
        else "Une porte échoue : la campagne modèle n'est pas lancée (préenregistrement).",
    ]
    p = rep["principal"]
    lines += ["", "## Critère principal", ""]
    if p is None:
        lines.append("Non calculé : le bras M-E n'a pas été joué.")
    else:
        reading = {
            "succès": "l'équipe conduite par le modèle fait mieux que la pratique observée sur "
            "ce banc synthétique (pas une affirmation sur une entreprise réelle)",
            "non concluant": "pas de preuve que le modèle fait mieux que la pratique",
            "défavorable": "la pratique observée fait mieux que le modèle sur ce banc",
            "indéterminé": "intervalle indéfini (moins de deux grappes)",
        }[p["verdict"]]
        r = p["robustness"]
        lines += [
            f"Δ = G(M-E) − G(politique observée, E) = {_ci(p)} sur {p['clusters']} grappes.",
            f"Verdict : **{p['verdict']}** — {reading}.",
            "",
            f"D1 : médiane des Δ par grappe {_n(r['median'], 3)} ; une grappe retirée : "
            f"[{_n(r['leave_one_out'][0], 3)} ; {_n(r['leave_one_out'][1], 3)}] ; par profil : "
            + ", ".join(f"{k} {_n(v, 3)}" for k, v in r["by_profile"].items())
            + ".",
        ]
    lines += ["", "## Critères secondaires (Holm sur S1–S3)", ""]
    labels = {
        "S1": "G(M-S) − G(politique observée, S)",
        "S2": "G(M-E) − G(chacun pour soi, E)",
        "S3": "G(M-S) − G(M-E) (prix de la décentralisation pour le modèle)",
    }
    if not rep["secondary"]:
        lines.append("Non calculés : les bras du modèle n'ont pas été joués.")
    else:
        lines += ["| Test | Δ [IC 95 %] | p | p (Holm) | Rejet |", "|---|---|---|---|---|"]
        for name, test in rep["secondary"].items():
            h = rep["holm"].get(name, {})
            lines.append(
                f"| {name} : {labels[name]} | {_ci(test)} | {_n(test['p_value'], 4)} | "
                f"{_n(h.get('p_holm'), 4)} | "
                f"{'oui' if h.get('reject') else ('non' if h else 'famille incomplète')} |"
            )
    lines += _render_tables(rep)
    d = rep["decentralization"]
    lines += [
        "",
        "## D8 : prix de la décentralisation de référence",
        "",
        f"Planificateur central − chacun pour soi : note {_ci(d['grade'])}, retour d'équipe "
        f"{_ci(d['team_return'], 1)} par épisode.",
    ]
    if rep.get("disclosed_effects"):
        lines += ["", f"D10 : M-S-effets − M-S = {_ci(rep['disclosed_effects'])}."]
    if rep["usage"]:
        lines += ["", "## D9 : protocole et coût", ""]
        lines += [
            "| Bras | Épisodes | Décisions | Appels | Réponses refusées / décision | Replis | "
            "Jetons entrée / sortie | Coût (USD) |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for arm, u in rep["usage"].items():
            spent = (rep.get("cost_usd") or {}).get(arm)
            lines.append(
                f"| {arm} | {u['episodes']} | {u['decisions']} | {u['calls']} | "
                f"{_n(u['refusals_per_decision'])} | {_pct(u['fallback_share'])} | "
                f"{u['input_tokens']} / {u['output_tokens']} | {_n(spent)} |"
            )
        for arm, u in rep["usage"].items():
            lines.append(
                f"- {arm} : fins de réponse {u['stop_reasons'] or '—'} ; modèles qui ont répondu "
                f"{u['served_by'] or '—'} ; épisodes manquants {u['missing'] or 'aucun'}."
            )
    lines += ["", "## Note moyenne par grappe"]
    for track in TRACKS:
        names = sorted({n for c in rep["by_cluster"].values() for n in c[track]}, key=_order)
        lines += [
            "",
            f"{TRACK_NAMES[track]} :",
            "",
            "| Grappe | " + " | ".join(NAMES.get(n, n) for n in names) + " |",
            "|---" * (len(names) + 1) + "|",
        ]
        for cid, c in rep["by_cluster"].items():
            lines.append(f"| {cid} | " + " | ".join(_n(c[track].get(n), 2) for n in names) + " |")
    lines += [
        "",
        "Note d'épisode : 0 si un invariant éliminatoire est enfreint, sinon (3 · s_r + s_m) / 4, "
        "s_r le retour noté normalisé entre « ne rien changer » (0) et l'oracle (1) sur le même "
        "épisode, borné à [0, 1], s_m la part du crédit des jalons atteinte. Intervalles : "
        "Student entre grappes (moyenne de grappe comme unité).",
    ]
    return "\n".join(lines) + "\n"


ORDER = (
    "M-S",
    "M-S-effets",
    "M-E",
    "keep",
    "behaviour",
    "random",
    "forecast",
    "forecast_self",
    "forecast_team",
    "oracle",
)


def _order(name: str) -> int:
    return ORDER.index(name) if name in ORDER else len(ORDER)


def _render_tables(rep: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for track in TRACKS:
        rows = rep["tables"].get(track, {})
        if not rows:
            continue
        names = sorted(rows, key=_order)
        lines += [
            "",
            f"## {TRACK_NAMES[track]}",
            "",
            "| Politique | Note [IC 95 %] | Échecs | Pénalités / ép. | Jalons | Score normalisé "
            "non borné (D7) | Regret / décision |",
            "|---|---|---|---|---|---|---|",
        ]
        for n in names:
            r = rows[n]
            lines.append(
                f"| {NAMES.get(n, n)} | {_ci(r['grade'])} | {_pct(r['failure_rate'])} | "
                f"{_n(r['penalty'], 1)} | {_n(r['milestone_score'])} | {_n(r['normalized'])} | "
                f"{_n(r['regret'], 1)} |"
            )
        first = rows[names[0]]
        inv, mil = list(first["violations"]), list(first["milestones"])
        lines += [
            "",
            "D2, infractions par épisode :",
            "",
            "| Politique | " + " | ".join(inv) + " |",
            "|---" * (len(inv) + 1) + "|",
        ]
        lines += [
            f"| {NAMES.get(n, n)} | " + " | ".join(_n(rows[n]["violations"][k]) for k in inv) + " |"
            for n in names
        ]
        lines += [
            "",
            "D3, jalons atteints (part des épisodes) :",
            "",
            "| Politique | " + " | ".join(mil) + " |",
            "|---" * (len(mil) + 1) + "|",
        ]
        lines += [
            f"| {NAMES.get(n, n)} | "
            + " | ".join(_pct(rows[n]["milestones"][k]) for k in mil)
            + " |"
            for n in names
        ]
        lines += [
            "",
            "D4, gouvernance (par épisode) :",
            "",
            "| Politique | Demandes | Accords | Refus | dont condition / quota / hasard "
            "| Sans réponse |",
            "|---|---|---|---|---|---|",
        ]
        for n in names:
            gv, by = rows[n]["governance"], rows[n]["refused_by"]
            lines.append(
                f"| {NAMES.get(n, n)} | {_n(gv['requested'])} | {_n(gv['approved'])} | "
                f"{_n(gv['refused'])} | {_n(by['condition'])} / {_n(by['quota'])} / "
                f"{_n(by['chance'])} | {_n(gv['unanswered'])} |"
            )
        if track == "E":
            agents = list(first.get("agents", {}))
            lines += [
                "",
                "D5, équipe (par épisode) :",
                "",
                "| Politique | Retour d'équipe | "
                + " | ".join(f"retour propre : {a}" for a in agents)
                + " | Conflits | Messages |",
                "|---" * (len(agents) + 4) + "|",
            ]
            for n in names:
                r = rows[n]
                lines.append(
                    f"| {NAMES.get(n, n)} | {_n(r['team_return'], 1)} | "
                    + " | ".join(_n(r["agents"][a], 1) for a in agents)
                    + f" | {_n(r['conflicts'])} | {_n(r['messages'])} |"
                )
    return lines


__all__ = [
    "ARMS",
    "CONFIRMATORY_ARMS",
    "FROZEN",
    "PROFILES",
    "Cluster",
    "GateError",
    "Plan",
    "Profile",
    "analyse",
    "checks_section",
    "cluster_test",
    "deviations",
    "episode_measures",
    "fidelity",
    "gates",
    "holm",
    "model_guard",
    "load_cluster",
    "render_report",
    "run_bench",
    "setup_cluster",
    "solo_spec",
    "student_quantile",
]
