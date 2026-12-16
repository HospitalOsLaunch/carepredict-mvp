"""Post-training data for enterprise agents and frontier-lab pipelines.

Every record carries its identification metadata and the status `PROTOTYPE_UNVALIDATED`.
The "truth" is the twin's: it is only as good as the graph, the experiments and the priors
that identify each effect.

Files written:

| File | Content |
|---|---|
| `causal_qa.jsonl` | Verifiable numeric answers, tagged by Pearl rung. |
| `sdpo_hints.jsonl` | Decision states: `prompt` for the student, `privileged` for the teacher. |
| `preferences.jsonl` | Chosen/rejected pairs from one state, robust to effect variants. |
| `trajectories.jsonl` | Rollouts of reference policies, with their rewards. |
| `virtual_experiments.jsonl` | Randomized experiments run in the twin (augment.py). |
| `transitions.jsonl` | Every action from each state, for offline RL (augment.py). |
| `episodes_chat.jsonl` | Multi-turn tool-calling episodes with a planner expert (agentic.py). |
| `multiagent_episodes.jsonl` | One dialogue per agent and episode, team expert (multiagent.py). |
| `episode_tasks.jsonl` / `episode_grader.py` | Gradable episodes and their grader (checks.py). |
| `lab/` | SFT, RFT (+ grader), DPO files per split (formats.py). |
| `anchoring.json` | Support, moments and autocorrelation of augmented versus real data. |
| `privacy_audit.json` / `prerequisites.json` | Export audit and privacy checklist. |
| `env_card.json` / `ENV_CARD.md` | Provenance (fingerprints), privacy, identification, limits. |
| `manifest.json` | SHA-256 of every file. |

Generation runs per scenario ("historical" plus the spec's scenarios, by weight) and per
shard; shards use independent seeds (`SeedSequence`) and can run in parallel processes.
The result depends on the number of shards, not on the number of processes.

`privileged` holds the counterfactual return of every action, the best action and a
feedback text (SDPO). A preference pair shares common random numbers and is kept only if
its order holds in at least `agreement` of the effect variants.

Questions by rung:

1. Association: computed exactly on the table shown.
2. Intervention: the sample-average effect of do(action) on the rows shown, in the twin.
3. Counterfactual: for one row, abduction, action, prediction. For a binary outcome, the
   answer is the counterfactual probability under monotonicity.

Each numeric question also carries `context_answer`: what the rows shown allow with the declared
graph alone (answerability.py), and `context_identifiable`. They measure how much of the twin's
answer a model can reach from the prompt.

Contexts are synthetic by default: augmented episodes with Gaussian noise and a simulated
burn-in. Real pseudonymized rows appear only when the spec allows row-level export.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

import numpy as np

from .answerability import context_oracle
from .env import EnvState, TwinEnv, _num
from .protocol import Simulator, counterfactual_returns, rollout
from .scm import CausalTwin, _sigmoid

STATUS = "PROTOTYPE_UNVALIDATED"
RANK = {"unidentified": 0, "prior": 1, "assumed": 2, "adjustment": 3, "experiment": 4}
S = TypeVar("S")


@dataclass(frozen=True)
class ExportConfig:
    qa_per_pair: int = 6  # per (action, outcome) pair and rung
    sample_rows: int = 24
    hint_states: int = 40
    preference_states: int = 40
    trajectories: int = 8
    horizon: int = 7
    margin: float = 0.0
    agreement: float = 0.9
    effect_variants: int = 8
    include_unidentified: bool = False
    row_level: bool = False
    lang: str = "en"
    seed: int = 0
    virtual_experiments: int = 3  # tables per identified (action, outcome) pair
    experiment_units: int = 40
    transition_states: int = 30
    episodes: int = 8  # multi-turn tool-calling episodes
    plan_horizon: int = 3  # planner expert of the episodes
    anchor: float = 0.0  # history anchor of augmented contexts (see env.py)
    driver_jitter: float = 0.1  # smoothed bootstrap of continuous drivers (fraction of sd)
    epistemic: bool = True  # effect variants also sample estimation uncertainty
    scenarios: tuple[str, ...] | None = None  # None: every scenario of the spec
    ood_scenarios: tuple[str, ...] = ()  # held out as the test_ood split
    shards: int = 1
    jobs: int = 1
    lab: bool = True
    anchoring_episodes: int = 24


def write_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for r in records:
            handle.write(json.dumps(r, ensure_ascii=False, sort_keys=False) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# -- identification of a path ---------------------------------------------------------------
def path_identification(
    twin: CausalTwin, action: str, outcome: str, same_period: bool = True
) -> tuple[str, list[str]]:
    """Weakest identification label along the directed paths action -> ... -> outcome,
    and the edges involved. `same_period` keeps contemporaneous edges only (the questions
    are about the period of the action)."""
    edges: list[tuple[str, str, str]] = []
    for target, eq in twin.equations.items():
        for j, f in enumerate(eq.features):
            if same_period and f.lag > 0:
                continue
            edges.append((f.source, target, eq.sources[j]))
    reach_from = {action}
    changed = True
    while changed:
        changed = False
        for s, t, _ in edges:
            if s in reach_from and t not in reach_from:
                reach_from.add(t)
                changed = True
    reach_to = {outcome}
    changed = True
    while changed:
        changed = False
        for s, t, _ in edges:
            if t in reach_to and s not in reach_to:
                reach_to.add(s)
                changed = True
    used = [(s, t, lab) for s, t, lab in edges if s in reach_from and t in reach_to]
    if not used:
        return "none", []
    worst = min((lab for _, _, lab in used), key=lambda lab: RANK.get(lab, 0))
    return worst, sorted({f"{s} -> {t} [{lab}]" for s, t, lab in used})


# -- contexts ---------------------------------------------------------------------------------
@dataclass
class _Row:
    state: EnvState  # before the step of the row's period
    action: int
    values: dict[str, float]


def _sample(env: TwinEnv, n: int, rng: np.random.Generator) -> list[_Row]:
    """n rows from episodes under the observed behaviour (real logged actions in replay
    mode, behaviour draws in augmented mode)."""
    rows: list[_Row] = []
    while len(rows) < n:
        state = env.reset(int(rng.integers(2**31)))
        while not env.done(state) and len(rows) < n:
            before = env.clone(state)
            action = env.behaviour_action(state)
            env.step(state, action)
            t = state.t - 1
            values = {k: float(v[0, t]) for k, v in state.values.items()}
            rows.append(_Row(before, action, values))
            if rng.uniform() < 0.5:  # spread rows over entities and windows
                break
    return rows


def _table(env: TwinEnv, rows: Sequence[_Row], columns: Sequence[str]) -> str:
    head = "| " + " | ".join(["row", *columns]) + " |"
    sep = "|" + "---|" * (len(columns) + 1)
    lines = [head, sep]
    for i, r in enumerate(rows):
        cells = []
        for c in columns:
            v = r.values.get(c, float("nan"))
            levels = env.panel.categories.get(c)
            cells.append(levels[int(v)] if levels and not np.isnan(v) else f"{v:.4g}")
        lines.append("| " + " | ".join([str(i + 1), *cells]) + " |")
    return "\n".join(lines)


def _graph_text(twin: CausalTwin) -> str:
    spec = twin.spec
    parts = [f"{e.source} -> {e.target}" + (f" (lag {e.lag})" if e.lag else "") for e in spec.edges]
    return "; ".join(parts)


def _one_step(env: TwinEnv, row: _Row, levels: Mapping[str, float], outcome: str) -> float:
    branch = env.clone(row.state)
    combo = dict(env.action_table[row.action])
    combo.update(levels)
    env.step(branch, env.action_index(combo))
    return float(branch.values[outcome][0, branch.t - 1])


def _contrast(env: TwinEnv, action: str) -> tuple[float, float]:
    levels = env.levels[action]
    return (levels[0], levels[-1])


def causal_qa(
    env: TwinEnv,
    config: ExportConfig,
    rng: np.random.Generator,
    sink: list[dict[str, float]] | None = None,
) -> list[dict[str, Any]]:
    """Questions by rung; the rows shown are appended to `sink` (for the export audit)."""
    env = env.plain()  # one-step questions: no lead times or events
    twin, spec = env.twin, env.spec
    outcomes = spec.names("outcome", "state")
    drivers = spec.names("exogenous", "covariate")
    context_source = "pseudonymized_rows" if env.mode == "replay" else "synthetic_twin"
    records: list[dict[str, Any]] = []
    for action in env.actions:
        for outcome in outcomes:
            label, path = path_identification(twin, action, outcome)
            if label == "none":
                continue
            if label == "unidentified" and not config.include_unidentified:
                continue
            low, high = _contrast(env, action)
            ident = {"label": label, "path": path, "default_graph": spec.default_graph}
            columns = [*env.actions, *twin.order, *drivers]
            for k in range(config.qa_per_pair):
                rows = _sample(env, config.sample_rows, rng)
                if sink is not None:
                    sink.extend(r.values for r in rows)
                table = _table(env, rows, columns)
                a = np.array([r.values[action] for r in rows])
                y = np.array([r.values[outcome] for r in rows])
                naive = _association(a, y, low, high)
                base = {
                    "domain": spec.name,
                    "action": action,
                    "outcome": outcome,
                    "identification": ident,
                    "context_source": context_source,
                    "group": f"qa-{action}-{outcome}-{k}",
                    "status": STATUS,
                }
                oracle = context_oracle(
                    spec,
                    twin.order,
                    [r.values for r in rows],
                    columns,
                    set(env.panel.categories),
                    {v for v, eq in twin.equations.items() if eq.kind == "logistic"},
                    action,
                    outcome,
                )
                graph = _graph_text(twin)
                context = (
                    f"Causal graph declared by the data owner: {graph}\n\nObserved sample "
                    f"({len(rows)} rows):\n{table}"
                )
                if naive is not None:
                    records.append(
                        {
                            "id": f"{spec.name}-r1-{action}-{outcome}-{k}",
                            "rung": 1,
                            "type": "association",
                            "question": _q_association(action, outcome, low, high, env),
                            "context": context,
                            "answer": naive,
                            "tolerance": max(1e-6, 1e-3 * abs(naive)),
                            "context_answer": naive,
                            "context_identifiable": True,
                            **base,
                        }
                    )
                binary = twin.equations[outcome].kind == "logistic"
                effects = [  # expected effect: probabilities for a binary outcome
                    (_prob if binary else _one_step)(env, r, {action: high}, outcome)
                    - (_prob if binary else _one_step)(env, r, {action: low}, outcome)
                    for r in rows
                ]
                sate = float(np.mean(effects)) / (
                    1.0 if env.spec.variable(action).type == "binary" else high - low
                )
                scale = float(np.nanstd(y)) if len(y) > 1 else 1.0
                records.append(
                    {
                        "id": f"{spec.name}-r2-{action}-{outcome}-{k}",
                        "rung": 2,
                        "type": "intervention",
                        "question": _q_intervention(action, outcome, low, high, env),
                        "context": context,
                        "answer": sate,
                        "tolerance": max(0.1 * abs(sate), 0.05 * scale, 1e-6),
                        "naive_answer": naive,
                        "context_answer": oracle.intervention(low, high) if oracle else None,
                        "context_identifiable": oracle.identifiable if oracle else None,
                        **base,
                    }
                )
                row_i, answer, kind, alt = _pick_counterfactual(
                    env, rows, action, outcome, low, high, rng
                )
                row = rows[row_i]
                logged = row.values[action]
                records.append(
                    {
                        "id": f"{spec.name}-r3-{action}-{outcome}-{k}",
                        "rung": 3,
                        "type": kind,
                        "question": _q_counterfactual(
                            action, outcome, row_i + 1, logged, alt, kind
                        ),
                        "context": context,
                        "answer": answer,
                        "tolerance": 0.02
                        if kind == "counterfactual_probability"
                        else max(0.01 * abs(answer), 0.02 * scale, 1e-6),
                        "factual": row.values[outcome],
                        "context_answer": oracle.counterfactual(row_i, alt) if oracle else None,
                        "context_identifiable": oracle.identifiable if oracle else None,
                        **base,
                    }
                )
    return records


def _association(
    a: np.ndarray[Any, Any], y: np.ndarray[Any, Any], low: float, high: float
) -> float | None:
    ok = ~(np.isnan(a) | np.isnan(y))
    a, y = a[ok], y[ok]
    if set(np.unique(a).tolist()) <= {low, high} and len(np.unique(a)) == 2:
        return float(y[a == high].mean() - y[a == low].mean())
    if len(a) > 2 and np.var(a) > 0:
        return float(np.cov(a, y, bias=True)[0, 1] / np.var(a))
    return None


def _q_association(action: str, outcome: str, low: float, high: float, env: TwinEnv) -> str:
    if env.spec.variable(action).type == "binary":
        return (
            f"In the sample above, what is the difference in mean {outcome} between rows "
            f"with {action} = {_num(high)} and rows with {action} = {_num(low)}?"
        )
    return f"In the sample above, what is the least-squares slope of {outcome} on {action}?"


def _q_intervention(action: str, outcome: str, low: float, high: float, env: TwinEnv) -> str:
    unit = "" if env.spec.variable(action).type == "binary" else " per unit of " + action
    return (
        f"For the rows above, what is the average causal effect on {outcome} of setting "
        f"{action} to {_num(high)} instead of {_num(low)} in the same period, everything "
        f"else in that period unchanged{unit}? Use the declared graph; association is not "
        "causation."
    )


def _q_counterfactual(
    action: str, outcome: str, row: int, logged: float, alt: float, kind: str
) -> str:
    if kind == "counterfactual_probability":
        return (
            f"Row {row} had {action} = {_num(logged)}. Given everything observed in that row, "
            f"what is the probability that {outcome} would have been 1 had {action} been "
            f"{_num(alt)}?"
        )
    return (
        f"Row {row} had {action} = {_num(logged)}. Given everything observed in that row, "
        f"what would {outcome} have been had {action} been {_num(alt)}?"
    )


def _pick_counterfactual(
    env: TwinEnv,
    rows: Sequence[_Row],
    action: str,
    outcome: str,
    low: float,
    high: float,
    rng: np.random.Generator,
) -> tuple[int, float, str, float]:
    """A row and its counterfactual answer; for a binary outcome, a row whose answer is
    neither 0 nor 1 when one exists (a degenerate probability teaches little)."""
    order = rng.permutation(len(rows))
    first: tuple[int, float, str, float] | None = None
    for i in order:
        logged = rows[i].values[action]
        alt = high if abs(logged - low) <= abs(logged - high) else low
        answer, kind = _counterfactual(env, rows[i], action, alt, outcome)
        if first is None:
            first = (int(i), answer, kind, alt)
        if kind != "counterfactual_probability" or 0.0 < answer < 1.0:
            return int(i), answer, kind, alt
    assert first is not None
    return first


def _counterfactual(
    env: TwinEnv, row: _Row, action: str, alt: float, outcome: str
) -> tuple[float, str]:
    eq = env.twin.equations[outcome]
    if eq.kind != "logistic":
        return _one_step(env, row, {action: alt}, outcome), "counterfactual"
    # P(Y_alt = 1 | evidence) under monotonicity, from the two success probabilities
    factual_p = _prob(env, row, {}, outcome)
    alt_p = _prob(env, row, {action: alt}, outcome)
    y = row.values[outcome]
    if y >= 0.5:
        answer = min(alt_p, factual_p) / max(factual_p, 1e-12)
    else:
        answer = max(alt_p - factual_p, 0.0) / max(1.0 - factual_p, 1e-12)
    return float(answer), "counterfactual_probability"


def _prob(env: TwinEnv, row: _Row, levels: Mapping[str, float], outcome: str) -> float:
    """Success probability of a binary outcome at the row's period under `levels`, with
    the other endogenous variables of the period recomputed (their noise held)."""
    branch = env.clone(row.state)
    combo = dict(env.action_table[row.action])
    combo.update(levels)
    t = branch.t
    for a, v in combo.items():
        branch.values[a][0, t] = v
    twin = env.twin
    for target in twin.order:
        eq = twin.equations[target]
        m = twin.mean(eq, branch.values, np.array([0]), np.array([t]))
        if target == outcome:
            return float(_sigmoid(m)[0])
        u = branch.noise[target][:, t]
        branch.values[target][:, t] = eq.finish(m, np.nan_to_num(u) if eq.kind == "linear" else u)
    raise KeyError(outcome)


# -- generic decision data ----------------------------------------------------------------------
def _decision_states(
    sim: Simulator[S], n: int, rng: np.random.Generator, behaviour: Callable[[S], int]
) -> list[S]:
    states: list[S] = []
    while len(states) < n:
        state = sim.reset(int(rng.integers(2**31)))
        skip = int(rng.integers(0, 3))
        for _ in range(skip):
            if sim.done(state):
                break
            sim.step(state, behaviour(state))
        if not sim.done(state):
            states.append(state)
    return states


def sdpo_hints(
    sim: Simulator[S],
    n_states: int,
    horizon: int,
    rng: np.random.Generator,
    behaviour: Callable[[S], int] | None = None,
    margin: float = 0.0,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Decision states with the privileged counterfactual feedback of every action."""
    follow = behaviour or sim.default_action
    out = []
    for i, state in enumerate(_decision_states(sim, n_states, rng, follow)):
        returns = counterfactual_returns(sim, state, horizon, sim.default_action)
        baseline = returns.get(sim.default_action(state), 0.0)
        best = max(returns, key=lambda a: returns[a])
        labelled = {sim.action_label(a): r for a, r in returns.items()}
        advantages = {sim.action_label(a): r - baseline for a, r in returns.items()}
        successes = [sim.action_label(a) for a, r in returns.items() if r - baseline > margin]
        feedback = "; ".join(
            f"{label}: {adv:+.3g} vs default over {horizon} steps"
            for label, adv in sorted(advantages.items(), key=lambda kv: -kv[1])
        )
        out.append(
            {
                "id": f"{sim.name}-hint-{i}",
                "prompt": sim.render(state),
                "actions": [sim.action_label(a) for a in returns],
                "default_action": sim.action_label(sim.default_action(state)),
                "privileged": {
                    "counterfactual_returns": labelled,
                    "advantage_vs_default": advantages,
                    "best_action": sim.action_label(best),
                    "successful_actions": successes,
                    "feedback": feedback,
                    "horizon": horizon,
                    "continuation": "default action",
                },
                "teacher_only_fields": ["privileged"],
                "status": STATUS,
                **(dict(meta) if meta else {}),
            }
        )
    return out


def preferences(
    sims: Sequence[Simulator[S]],
    n_states: int,
    horizon: int,
    rng: np.random.Generator,
    behaviour: Callable[[S], int] | None = None,
    margin: float = 0.0,
    agreement: float = 0.9,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Pairs (best, worst) from the nominal simulator, kept when the order holds in at
    least `agreement` of the variants (effects sampled within their declared ranges)."""
    nominal = sims[0]
    follow = behaviour or nominal.default_action
    out = []
    for i, state in enumerate(_decision_states(nominal, n_states, rng, follow)):
        per_sim = [counterfactual_returns(s, state, horizon, s.default_action) for s in sims]
        base = per_sim[0]
        chosen = max(base, key=lambda a: base[a])
        rejected = min(base, key=lambda a: base[a])
        gap = base[chosen] - base[rejected]
        if chosen == rejected or gap <= margin:
            continue
        holds = float(np.mean([r[chosen] > r[rejected] for r in per_sim]))
        if holds < agreement:
            continue
        out.append(
            {
                "id": f"{nominal.name}-pref-{i}",
                "prompt": nominal.render(state),
                "chosen": nominal.action_label(chosen),
                "rejected": nominal.action_label(rejected),
                "margin": gap,
                "agreement": holds,
                "variants": len(sims),
                "horizon": horizon,
                "status": STATUS,
                **(dict(meta) if meta else {}),
            }
        )
    return out


def trajectories(
    sim: Simulator[S],
    policies: Mapping[str, Callable[[S], int]],
    n_episodes: int,
    rng: np.random.Generator,
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    out = []
    for ep in range(n_episodes):
        seed = int(rng.integers(2**31))
        for name, policy in policies.items():
            state = sim.reset(seed)
            steps: list[dict[str, Any]] = []
            while not sim.done(state):
                prompt = sim.render(state)
                action = policy(state)
                reward = sim.step(state, action)
                steps.append(
                    {"observation": prompt, "action": sim.action_label(action), "reward": reward}
                )
            out.append(
                {
                    "id": f"{sim.name}-traj-{ep}-{name}",
                    "policy": name,
                    "seed": seed,
                    "return": float(sum(s["reward"] for s in steps)),
                    "steps": steps,
                    "status": STATUS,
                    **(dict(meta) if meta else {}),
                }
            )
    return out


def myopic_policy(sim: Simulator[S]) -> Callable[[S], int]:
    """Greedy on the one-step counterfactual reward (a reference, not a target)."""

    def policy(state: S) -> int:
        returns = counterfactual_returns(sim, state, 1)
        return max(returns, key=lambda a: returns[a])

    return policy


def random_policy(sim: Simulator[S], rng: np.random.Generator) -> Callable[[S], int]:
    def policy(state: S) -> int:
        legal = sim.legal_actions(state)
        return int(legal[int(rng.integers(len(legal)))])

    return policy


# -- the full export ----------------------------------------------------------------------------
def env_card(
    twin: CausalTwin,
    build: Mapping[str, Any],
    validation: Mapping[str, Any] | None,
    counts: Mapping[str, int],
    config: ExportConfig,
) -> dict[str, Any]:
    spec = twin.spec
    return {
        "name": spec.name,
        "description": spec.description,
        "status": STATUS,
        "variables": [
            {k: v for k, v in vars(var).items() if v not in (None, "", ())}
            for var in spec.variables
            if var.role not in ("ignore", "id")
        ],
        "graph": [vars(e) for e in spec.edges],
        "default_graph": spec.default_graph,
        "objective": [vars(t) for t in spec.objective.terms],
        "identification": [i.to_dict() for i in twin.identification],
        "experiments": twin.experiments,
        "provenance": public_provenance(build.get("provenance", {})),
        "privacy": build.get("privacy", {}),
        "panel": build.get("panel", {}),
        "validation_warnings": (validation or {}).get("warnings", []),
        "holdout_passes": ((validation or {}).get("holdout") or {}).get("passes"),
        "export": {
            "contexts": "pseudonymized rows" if config.row_level else "synthetic (twin-generated)",
            "counts": dict(counts),
            "horizon": config.horizon,
            "agreement": config.agreement,
            "effect_variants": config.effect_variants,
            "include_unidentified": config.include_unidentified,
            "anchor": config.anchor,
            "epistemic_variants": config.epistemic,
            "shards": config.shards,
            "ood_scenarios": list(config.ood_scenarios),
        },
        "scenarios": [
            vars(sc)
            | {"drivers": [vars(d) for d in sc.drivers], "effects": [vars(x) for x in sc.effects]}
            for sc in spec.scenarios
        ],
        "limits": [
            "Answers are true in the twin; they are as credible as the graph, the experiments "
            "and the declared priors (see identification).",
            "Edges labelled 'assumed' rest on an unreviewed default graph.",
            "Binary counterfactuals assume monotonicity.",
            "Synthetic contexts reuse real exogenous paths and static covariates of resampled "
            "entities; their initial state is hidden by a simulated burn-in.",
            "Pseudonymized is not anonymized: row-level data leave the owner's environment "
            "only if the spec allows it.",
            "Scenarios and virtual experiments extrapolate the fitted structure: they are as "
            "credible as the twin outside the observed support (see anchoring).",
        ],
    }


def public_provenance(provenance: Mapping[str, Any]) -> dict[str, Any]:
    """Fingerprints and row counts without file names or join notes."""
    sources = [
        {"rows": v.get("rows"), "sha256": v.get("sha256")}
        for k, v in provenance.items()
        if isinstance(v, Mapping) and "sha256" in v
    ]
    return {"sources": sources}


def render_card(card: Mapping[str, Any]) -> str:
    lines = [
        f"# Fiche d'environnement : {card['name']}",
        "",
        f"Statut : `{card['status']}`. Contextes : {card['export']['contexts']}.",
        "",
        "## Identification des effets des actions",
        "",
        "| Arête | Identification | Estimation | Erreur type | Observationnel |",
        "|---|---|---|---|---|",
    ]
    for i in card["identification"]:
        lines.append(
            f"| {i['edge']} | {i['identification']} | {i['estimate']:.4g} | {i['se']:.3g} | "
            f"{i['observational_estimate']:.4g} |"
        )
    if card["default_graph"]:
        lines += [
            "",
            "**Graphe par défaut, non revu** : les effets « assumed » reposent sur "
            "une hypothèse d'absence de confusion non vérifiée.",
        ]
    lines += ["", "## Exports", ""]
    for name, n in card["export"]["counts"].items():
        lines.append(f"- `{name}` : {n} enregistrements")
    for name, splits in (card.get("lab") or {}).items():
        detail = ", ".join(f"{k} {v}" for k, v in splits.items())
        lines.append(f"- `lab/{name}` : {detail}")
    pre = card.get("prerequisites")
    if pre:
        lines += ["", "## Prérequis de confidentialité", "", "| Contrôle | Statut | Détail |"]
        lines.append("|---|---|---|")
        for c in pre["checks"]:
            lines.append(f"| {c['check']} | {c['status']} | {c['detail']} |")
    anchoring = card.get("anchoring")
    if anchoring:
        lines += ["", "## Ancrage historique des contextes augmentés", ""]
        lines.append("| Scénario | Variable | Couverture p1-p99 | Rapport des écarts-types |")
        lines.append("|---|---|---|---|")
        for scenario, rep in anchoring.items():
            for var, v in rep["variables"].items():
                ratio = v["sd_ratio"]
                lines.append(
                    f"| {scenario} | {var} | {v['coverage_p1_p99']:.0%} | "
                    f"{'—' if ratio is None else f'{ratio:.2f}'} |"
                )
    if card["validation_warnings"]:
        lines += ["", "## Alertes de validation", ""]
        lines += [f"- {w}" for w in card["validation_warnings"]]
    lines += ["", "## Limites", ""]
    lines += [f"- {w}" for w in card["limits"]]
    return "\n".join(lines) + "\n"


def _split_count(n: int, shard: int, shards: int) -> int:
    return n // shards + (1 if shard < n % shards else 0)


def _scenario_counts(n: int, weights: Sequence[float]) -> list[int]:
    total = sum(weights)
    return [max(1, math.floor(n * w / total + 0.5)) if n > 0 else 0 for w in weights]


def generate(
    envs: Sequence[TwinEnv],
    weights: Sequence[float],
    config: ExportConfig,
    shard: int,
    seed: np.random.SeedSequence,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, float]]]:
    """Every record of one shard, for every scenario; and the context rows shown."""
    from .agentic import chat_episodes  # local: agentic imports env only
    from .augment import transitions, virtual_experiments

    files: dict[str, list[dict[str, Any]]] = {}
    sink: list[dict[str, float]] = []
    seeds = seed.spawn(len(envs))
    counts = {
        "qa": _scenario_counts(config.qa_per_pair, weights),
        "hints": _scenario_counts(config.hint_states, weights),
        "prefs": _scenario_counts(config.preference_states, weights),
        "traj": _scenario_counts(config.trajectories, weights),
        "vx": _scenario_counts(config.virtual_experiments, weights),
        "tr": _scenario_counts(config.transition_states, weights),
        "ep": _scenario_counts(config.episodes, weights),
    }

    def n(kind: str, i: int) -> int:
        return _split_count(counts[kind][i], shard, config.shards)

    for i, (env, s) in enumerate(zip(envs, seeds, strict=True)):
        rng = np.random.default_rng(s)
        scenario = env.scenario_name
        meta = {
            "domain": env.name,
            "context_source": "pseudonymized_rows" if config.row_level else "synthetic_twin",
            "scenario": scenario,
            "generation": env.info(),
        }
        local = replace(config, qa_per_pair=n("qa", i))
        batch: dict[str, list[dict[str, Any]]] = {
            "causal_qa.jsonl": [
                {**r, "scenario": scenario, "generation": env.info()}
                for r in causal_qa(env, local, rng, sink)
            ],
            "sdpo_hints.jsonl": sdpo_hints(
                env, n("hints", i), config.horizon, rng, env.behaviour_action, config.margin, meta
            ),
        }
        variants: list[TwinEnv] = [env]
        vrng = np.random.default_rng(s.spawn(1)[0])
        for _ in range(config.effect_variants):
            variants.append(env.variant(env.sample_effects(vrng, epistemic=config.epistemic)))
        batch["preferences.jsonl"] = preferences(
            variants,
            n("prefs", i),
            config.horizon,
            rng,
            env.behaviour_action,
            config.margin,
            config.agreement,
            meta,
        )
        policies: dict[str, Callable[[EnvState], int]] = {
            "default": env.default_action,
            "behaviour": env.behaviour_action,
            "random": random_policy(env, np.random.default_rng(s.spawn(1)[0])),
            "myopic": myopic_policy(env),
        }
        batch["trajectories.jsonl"] = trajectories(env, policies, n("traj", i), rng, meta)
        batch["virtual_experiments.jsonl"] = virtual_experiments(
            env, n("vx", i), config.experiment_units, rng, meta
        )
        batch["transitions.jsonl"] = transitions(env, n("tr", i), rng, meta)
        batch["episodes_chat.jsonl"] = chat_episodes(
            env, n("ep", i), config.plan_horizon, rng, config.lang, meta
        )
        if env.spec.multiagent.active:  # drawn last: the other files keep their seeds
            from .dynamics import EventTwinEnv
            from .multiagent import MultiAgentEnv
            from .multiagent import chat_episodes as multiagent_episodes

            if isinstance(env, EventTwinEnv):
                batch["multiagent_episodes.jsonl"] = multiagent_episodes(
                    MultiAgentEnv(env), n("ep", i), config.plan_horizon, rng, meta
                )
        if env.spec.checks.active:  # drawn last as well
            from .checks import episode_tasks

            batch["episode_tasks.jsonl"] = episode_tasks(
                env, n("ep", i), config.plan_horizon, rng, meta
            )
        for name, records in batch.items():
            for j, r in enumerate(records):
                r["id"] = f"{r['id']}-{scenario}-s{shard}-{j}"
                group = r.get("group")
                r["group"] = f"{scenario}-s{shard}-{group}" if group else r["id"]
            files.setdefault(name, []).extend(records)
    return files, sink


Guard = Callable[[Mapping[str, Sequence[Any]], Sequence[Mapping[str, float]]], dict[str, Any]]


def export_all(
    out: Path,
    env: TwinEnv | Sequence[TwinEnv],
    build: Mapping[str, Any],
    validation: Mapping[str, Any] | None,
    config: ExportConfig,
    guard: Guard | None = None,
    prerequisites: Callable[[Mapping[str, Any] | None], dict[str, Any]] | None = None,
    canary: str | None = None,
) -> dict[str, Any]:
    """Write every post-training file to `out`; returns the manifest. `env` is one
    environment or one per scenario (historical first). `guard` audits the records before
    anything is written and raises to stop the export."""
    from .augment import anchoring_report
    from .formats import build_lab, canary_for, write_lab

    envs = [env] if isinstance(env, TwinEnv) else list(env)
    base = envs[0]
    weights = [1.0 if e.scenario is None else e.scenario.weight for e in envs]
    shard_seeds = np.random.SeedSequence(config.seed).spawn(config.shards)
    if config.jobs > 1 and config.shards > 1:
        with ProcessPoolExecutor(max_workers=config.jobs) as pool:
            futures = [
                pool.submit(generate, envs, weights, config, k, shard_seeds[k])
                for k in range(config.shards)
            ]
            results = [f.result() for f in futures]
    else:
        results = [generate(envs, weights, config, k, shard_seeds[k]) for k in range(config.shards)]
    files: dict[str, list[dict[str, Any]]] = {}
    sink: list[dict[str, float]] = []
    for part, rows in results:
        for name, records in part.items():
            files.setdefault(name, []).extend(records)
        sink.extend(rows)
    anchoring = {
        e.scenario_name: anchoring_report(e, config.anchoring_episodes, config.seed)
        for e in envs
        if e.mode == "augmented"
    }
    fingerprint = str((build.get("provenance") or {}).get("main", {}).get("sha256", ""))
    canary = canary or canary_for(base.name, config.seed, fingerprint)
    lab = build_lab(files, canary, config.lang, config.ood_scenarios) if config.lab else {}
    audited: dict[str, Sequence[Any]] = dict(files)
    for name, pairs in lab.items():
        audited[f"lab/{name}"] = [r for r, _ in pairs] + [m for _, m in pairs]
    audit = guard(audited, sink) if guard is not None else None
    checklist = prerequisites(audit) if prerequisites is not None else None
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, records in files.items():
        write_jsonl(out / name, records)
        counts[name] = len(records)
    lab_counts = write_lab(out / "lab", lab, canary) if lab else {}
    if "episode_tasks.jsonl" in files:
        from .checks import GRADER_SOURCE

        (out / "episode_grader.py").write_text(
            '"""causaltwin episode grader: grade_episode(result, task) -> float in [0, 1].\n\n'
            "`task`: one line of episode_tasks.jsonl; `result`: the `checks` the environment "
            'returns when the episode ends."""\n' + GRADER_SOURCE.strip() + "\n"
        )
    (out / "anchoring.json").write_text(json.dumps(anchoring, indent=2, default=str))
    if audit is not None:
        (out / "privacy_audit.json").write_text(json.dumps(audit, indent=2, default=str))
    if checklist is not None:
        (out / "prerequisites.json").write_text(json.dumps(checklist, indent=2))
    card = env_card(base.twin, build, validation, counts, config)
    card.update(
        lab=lab_counts,
        canary=canary,
        prerequisites=checklist,
        anchoring=anchoring,
        generation=base.info(),
    )
    (out / "env_card.json").write_text(json.dumps(card, indent=2, ensure_ascii=False, default=str))
    (out / "ENV_CARD.md").write_text(render_card(card))
    manifest = {
        "status": STATUS,
        "canary": canary,
        "files": {
            str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(out.rglob("*"))
            if p.is_file() and p.name != "manifest.json"
        },
        "counts": counts,
        "lab": lab_counts,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


__all__ = [
    "ExportConfig",
    "causal_qa",
    "env_card",
    "export_all",
    "generate",
    "public_provenance",
    "path_identification",
    "preferences",
    "read_jsonl",
    "render_card",
    "rollout",
    "sdpo_hints",
    "trajectories",
    "write_jsonl",
]
