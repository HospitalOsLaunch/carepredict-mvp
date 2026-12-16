"""Episode evaluation: an agent drives whole episodes and is compared, episode by episode,
with reference policies on the same seeds.

The one-step evaluation (`evaluate.py`) measures causal inference. This one measures
conduct over time, where the event layer matters: lead times to anticipate, commitments that
cannot be withdrawn, delayed consequences to avert, a look-ahead budget to spend well.

Reference policies, all run on the same episodes (same seeds, hence the same exogenous
future: differences between policies are paired):

- `keep`: change nothing (the current decisions stand);
- `behaviour`: the observed behaviour, made feasible;
- `random`: a uniform draw among the legal actions;
- `forecast`: the best expected return over the planning horizon, estimated on forecast
  branches (fresh future noise, the same branches as the look-ahead). It knows the twin but
  not the future: the honest ceiling of an agent that would preview every action for free;
- `oracle`: the best counterfactual return over the planning horizon on the realized future
  (privileged information). The upper reference.

Per decision, the regret is the gap between the best counterfactual return over
`regret_horizon` periods (then "change nothing") and the return of the action taken, on the
realized future: an exact, ex post credit assignment. The normalized score is
(R - R_keep) / (R_oracle - R_keep): 0 for changing nothing, 1 for the oracle.

The model agent is stateless: each call carries the rendered state (operating rules, events,
changes in flight, frozen levers, look-ahead budget), the recent history and, within the
period, the look-ahead results and the reason a previous answer was refused. No assistant
turn is replayed, so the backend is the same single-turn backend as `evaluate.py`. An answer
that cannot be read or is not legal is asked again once with the reason, then the agent
keeps its decisions for the period (counted as a fallback).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .agentic import planner_policy
from .checks import check_row, graded_return, render_checks, rules
from .dynamics import EventState, EventTwinEnv, forecast_returns
from .env import EnvState, TwinEnv, _fmt
from .evaluate import Backend, Completion
from .export import read_jsonl
from .protocol import counterfactual_returns
from .spec import Checks

STATUS = "PROTOTYPE_UNVALIDATED"
REFERENCES = ("keep", "behaviour", "random", "forecast", "oracle")
EPISODE_SALT = 0xE915  # seeds disjoint from the export's draws
HISTORY = 5

WORDS = {
    "en": {
        "system": (
            "You run {name} for {periods} periods. Each period you see the state of the "
            "business, the operating rules and what happened since your last decision. Maximize "
            "the total reward over the whole episode, not the reward of the period: decisions "
            "take effect as the operating rules say (lead times, commitments, frozen levers, "
            "delayed consequences). End your answer with one JSON object on its own line: the "
            "level of every lever, for example {example}. A lever you leave out keeps its "
            "current level."
        ),
        "preview": (
            " Before deciding you may run a look-ahead simulation (budget and cost shown in the "
            'state): answer {{"preview": {example}}} instead, and you will be asked again with '
            "the projection."
        ),
        "history": "Recent periods",
        "reward": "reward",
        "events": "events",
        "progress": "Period {k} of {n}. Total reward so far: {total}.",
        "previews": "Look-ahead simulations this period",
        "projection": (
            "{action} over {steps} period(s): projected return {mean} (sd {sd}), events {rates}"
        ),
        "refused": "Your previous answer was refused: {reason}. Answer with a valid JSON object.",
        "none": "none",
        "effects": (
            "Identified causal effects (change of the outcome per unit of the lever, same period "
            "unless a lag is shown):"
        ),
        "effect": "- {source} → {target}{lag}: {estimate} (identified by {label}, se {se})",
        "lag": " (lag {n})",
    },
    "fr": {
        "system": (
            "Tu pilotes {name} pendant {periods} périodes. À chaque période, tu vois l'état de "
            "l'activité, les règles de fonctionnement et ce qui a eu lieu depuis ta dernière "
            "décision. Maximise la récompense totale sur tout l'épisode, pas celle de la "
            "période : les décisions prennent effet comme le disent les règles (délais, "
            "engagements, leviers gelés, conséquences différées). Termine ta réponse par un "
            "objet JSON seul sur sa ligne : le niveau de chaque levier, par exemple {example}. "
            "Un levier omis garde son niveau courant."
        ),
        "preview": (
            " Avant de décider, tu peux lancer une simulation d'anticipation (budget et coût "
            'indiqués dans l\'état) : réponds alors {{"preview": {example}}}, et la question '
            "te sera reposée avec la projection."
        ),
        "history": "Périodes récentes",
        "reward": "récompense",
        "events": "événements",
        "progress": "Période {k} sur {n}. Récompense totale à ce jour : {total}.",
        "previews": "Simulations d'anticipation de cette période",
        "projection": (
            "{action} sur {steps} période(s) : retour projeté {mean} (écart-type {sd}), "
            "événements {rates}"
        ),
        "refused": "Ta réponse précédente a été refusée : {reason}. Réponds avec un objet JSON "
        "valide.",
        "none": "aucun",
        "effects": (
            "Effets causaux identifiés (variation du résultat par unité du levier, même période "
            "sauf retard indiqué) :"
        ),
        "effect": (
            "- {source} → {target}{lag} : {estimate} (identifié par {label}, écart-type {se})"
        ),
        "lag": " (retard {n})",
    },
}


@dataclass(frozen=True)
class Episode:
    id: str
    scenario: str
    seed: int


def episode_set(scenarios: Sequence[str], n: int, seed: int = 0) -> list[Episode]:
    """`n` episodes spread over the scenarios, seeds from their own seed sequence."""
    seeds = np.random.SeedSequence([seed, EPISODE_SALT]).generate_state(max(n, 1))
    return [
        Episode(f"{scenarios[k % len(scenarios)]}-{k:03d}", scenarios[k % len(scenarios)], int(s))
        for k, s in enumerate(seeds[:n])
    ]


@dataclass
class Decision:
    action: int
    info: dict[str, Any] = field(default_factory=dict)


Agent = Callable[[TwinEnv, EnvState, Sequence[Mapping[str, Any]]], Decision]


# -- reference policies ------------------------------------------------------------------------
def reference_agent(name: str, horizon: int, samples: int) -> Callable[[TwinEnv, int], Agent]:
    """Factory: reference policy `name` for an environment and an episode seed."""

    def make(env: TwinEnv, seed: int) -> Agent:
        if name == "keep":
            return lambda e, s, h: Decision(e.default_action(s))
        if name == "behaviour":
            return lambda e, s, h: Decision(e.behaviour_action(s))
        if name == "random":
            rng = np.random.default_rng([seed, 3])

            def draw(e: TwinEnv, s: EnvState, h: Sequence[Mapping[str, Any]]) -> Decision:
                legal = e.legal_actions(s)
                return Decision(int(legal[int(rng.integers(len(legal)))]))

            return draw
        if name == "forecast":

            def plan(e: TwinEnv, s: EnvState, h: Sequence[Mapping[str, Any]]) -> Decision:
                returns = forecast_returns(e, s, horizon, samples)
                return Decision(max(returns, key=lambda a: returns[a]))

            return plan
        if name == "oracle":
            policy = planner_policy(env, horizon)
            return lambda e, s, h: Decision(policy(s))
        raise ValueError(f"unknown reference policy {name!r}")

    return make


# -- the model agent ---------------------------------------------------------------------------
MAX_DECODE_ATTEMPTS = 10_000


def last_json_object(text: str) -> dict[str, Any] | None:
    """The last top-level JSON object in a text (nested objects are read whole)."""
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    i = 0
    for _ in range(MAX_DECODE_ATTEMPTS):  # bounded work on adversarial replies
        j = text.find("{", i)
        if j < 0:
            return found
        try:
            obj, end = decoder.raw_decode(text, j)
        except json.JSONDecodeError:
            i = j + 1
            continue
        if isinstance(obj, dict):
            found = obj
        i = end
    return found


def _levels(env: TwinEnv, data: Any) -> dict[str, float]:
    if not isinstance(data, Mapping) or not data:
        raise ValueError("expected a JSON object of lever levels")
    unknown = set(data) - set(env.actions)
    if unknown:
        raise ValueError(f"unknown levers {sorted(unknown)}")
    try:
        return {str(k): float(v) for k, v in data.items()}
    except (TypeError, ValueError) as exc:
        raise ValueError("lever levels must be numbers") from exc


def _example(env: TwinEnv, state: EnvState) -> str:
    return env.action_label(env.default_action(state))


def system_prompt(env: TwinEnv, state: EnvState, disclose_effects: bool = False) -> str:
    """Instructions; with `disclose_effects`, the identified effects of the levers (the task
    becomes planning with a known causal model instead of also learning it)."""
    words = WORDS.get(env.lang, WORDS["en"])
    example = _example(env, state)
    text = words["system"].format(name=env.name, periods=env.horizon, example=example)
    text += " " + env.objective_text()
    if isinstance(env, EventTwinEnv) and env.dynamics.preview_budget:
        text += words["preview"].format(example=example)
    if disclose_effects and env.twin.identification:
        lines = [words["effects"]]
        for i in env.twin.identification:
            lines.append(
                words["effect"].format(
                    source=i.source,
                    target=i.target,
                    lag=words["lag"].format(n=i.lag) if i.lag else "",
                    estimate=f"{i.estimate:+.4g}",
                    label=i.label,
                    se=f"{i.se:.2g}",
                )
            )
        text += "\n\n" + "\n".join(lines)
    return text


def user_prompt(
    env: TwinEnv,
    state: EnvState,
    history: Sequence[Mapping[str, Any]],
    previews: Sequence[Mapping[str, Any]] = (),
    refused: str = "",
) -> str:
    words = WORDS.get(env.lang, WORDS["en"])
    lines = [env.render(state), ""]
    if history:
        lines.append(f"{words['history']}:")
        for h in history[-HISTORY:]:
            events = "; ".join(h["events"]) if h["events"] else words["none"]
            lines.append(
                f"- {h['period']}: {h['action']} → {words['reward']} {_fmt(h['reward'])} "
                f"({words['events']}: {events})"
            )
    k = len(history) + 1
    total = sum(float(h["reward"]) for h in history)
    lines.append(words["progress"].format(k=k, n=env.horizon, total=_fmt(total)))
    if previews:
        lines.append(f"{words['previews']}:")
        for p in previews:
            rates = ", ".join(f"{n} {r:.2f}" for n, r in p["event_rate"].items()) or words["none"]
            lines.append(
                "- "
                + words["projection"].format(
                    action=p["action"],
                    steps=p["steps"],
                    mean=_fmt(p["projected_return"]),
                    sd=_fmt(p["projected_sd"]),
                    rates=rates,
                )
            )
    if refused:
        lines.append(words["refused"].format(reason=refused))
    return "\n".join(lines)


def model_agent(backend: Backend, max_retries: int = 1, disclose_effects: bool = False) -> Agent:
    """The model behind `backend`, one stateless call per question (see the module doc)."""

    def act(env: TwinEnv, state: EnvState, history: Sequence[Mapping[str, Any]]) -> Decision:
        info: dict[str, Any] = {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "stop_reasons": [],
            "served_by": [],
            "replies": [],
            "previews": [],
            "refusals": [],
            "fallback": False,
        }
        refused = ""
        system = system_prompt(env, state, disclose_effects)
        budget = env.dynamics.preview_budget if isinstance(env, EventTwinEnv) else 0
        while True:
            prompt = user_prompt(env, state, history, info["previews"], refused)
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
                obj = last_json_object(done.text)
                if obj is None:
                    raise ValueError("no JSON object in the answer")
                if set(obj) == {"preview"}:
                    if not isinstance(env, EventTwinEnv) or not budget:
                        raise ValueError("this environment has no look-ahead")
                    if isinstance(state, EventState) and state.previews >= budget:
                        raise ValueError("no look-ahead simulation left in this episode")
                    levels = _levels(env, obj["preview"])
                    action = env.action_index(levels, env.keep_levels(state))
                    info["previews"].append(env.preview(state, action))
                    refused = ""
                    continue
                levels = _levels(env, obj)
                action = env.action_index(levels, env.keep_levels(state))
                if action not in env.legal_actions(state):
                    why = env.why_illegal(state, action) if isinstance(env, EventTwinEnv) else ""
                    raise ValueError(why or "this action is not allowed now")
                return Decision(action, info)
            except ValueError as exc:
                refused = str(exc)
                info["refusals"].append(refused)
                if len(info["refusals"]) > max_retries:
                    info["fallback"] = True
                    return Decision(env.default_action(state), info)

    return act


# -- running episodes --------------------------------------------------------------------------
def run_episode(
    env: TwinEnv, episode: Episode, agent: Agent, regret_horizon: int = 3
) -> dict[str, Any]:
    """Play one episode; every decision is graded against the counterfactual returns of the
    legal actions on the realized future (computed before the agent acts, never shown)."""
    state = env.reset(episode.seed)
    history: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    while not env.done(state):
        seen = list(env.observe(state).get("events", []))
        returns = counterfactual_returns(env, state, regret_horizon)
        best = max(returns.values())
        decision = agent(env, state, history)
        label = str(env.panel.label(state.origin + state.t))
        reward = env.step(state, decision.action)
        chosen = returns.get(decision.action, float("nan"))
        after = [] if env.done(state) else list(env.observe(state).get("events", []))
        steps.append(
            {
                "period": label,
                "action": env.action_label(decision.action),
                "reward": reward,
                "regret": best - chosen,
                "best": best,
                "legal": len(returns),
                "events_seen": seen,
                **decision.info,
            }
        )
        history.append(
            {
                "period": label,
                "action": env.action_label(decision.action),
                "reward": reward,
                "events": after,
            }
        )
    counts: dict[str, int] = {}
    checks = None
    if isinstance(env, EventTwinEnv):
        for e in env.events(state):
            counts[e["kind"]] = counts.get(e["kind"], 0) + 1
            if e["kind"] == "refused":  # governance: why the approver said no
                key = f"refused:{e['why']}"
                counts[key] = counts.get(key, 0) + 1
        checks = env.check_summary(state)
    record = {
        "id": episode.id,
        "scenario": episode.scenario,
        "seed": episode.seed,
        "return": state.total,
        "periods": len(steps),
        "events": counts,
        "steps": steps,
        "error": None,
    }
    if checks is not None:
        record["checks"] = checks
    return record


def run_references(
    episodes: Sequence[Episode],
    envs: Mapping[str, TwinEnv],
    policies: Sequence[str] = REFERENCES,
    horizon: int = 3,
    samples: int = 8,
    regret_horizon: int = 3,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Every reference policy on every episode: {policy: {episode id: record}}."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for name in policies:
        make = reference_agent(name, horizon, samples)
        out[name] = {}
        for ep in episodes:
            env = envs[ep.scenario]
            out[name][ep.id] = run_episode(env, ep, make(env, ep.seed), regret_horizon)
    return out


def load_episodes(path: Path) -> dict[str, dict[str, Any]]:
    """Completed episodes (the last success per id)."""
    out: dict[str, dict[str, Any]] = {}
    if path.exists():
        for record in read_jsonl(path):
            if record.get("error") is None:
                out[str(record["id"])] = record
    return out


def _play(env: TwinEnv, episode: Episode, agent: Agent, regret_horizon: int) -> dict[str, Any]:
    start = time.monotonic()
    try:
        record = run_episode(env, episode, agent, regret_horizon)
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
    envs: Mapping[str, TwinEnv],
    agent: Agent,
    out: Path,
    concurrency: int = 4,
    limit: int | None = None,
    regret_horizon: int = 3,
    max_consecutive_errors: int = 3,
    progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """Play every episode not yet completed in `out` (JSONL, appended as episodes finish);
    episodes run in parallel, the periods of an episode in order."""
    done = load_episodes(out)
    todo = [e for e in episodes if e.id not in done]
    if limit is not None:
        todo = todo[:limit]
    out.parent.mkdir(parents=True, exist_ok=True)
    counts = {"played": 0, "completed": 0, "errors": 0, "skipped": len(episodes) - len(todo)}
    streak = 0
    queue = iter(todo)
    with ThreadPoolExecutor(max(1, concurrency)) as pool, out.open("a") as fh:
        running: set[Future[dict[str, Any]]] = set()

        def fill() -> None:
            while len(running) < max(1, concurrency) and streak < max_consecutive_errors:
                ep = next(queue, None)
                if ep is None:
                    return
                running.add(pool.submit(_play, envs[ep.scenario], ep, agent, regret_horizon))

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
    envs: Mapping[str, TwinEnv],
    output_tokens: float,
    price_in: float,
    price_out: float,
    calls_per_period: float = 1.5,
) -> dict[str, Any]:
    """Rough cost before running: prompt length measured on the first state of each
    episode (characters / 4, plus the history), `calls_per_period` calls per period."""
    tokens_in = 0.0
    calls = 0.0
    for ep in episodes:
        env = envs[ep.scenario]
        state = env.reset(ep.seed)
        prompt = system_prompt(env, state) + user_prompt(env, state, [])
        periods = env.horizon
        per_call = len(prompt) / 4 + 60 * min(HISTORY, periods) / 2
        calls += periods * calls_per_period
        tokens_in += per_call * periods * calls_per_period
    tokens_out = calls * output_tokens
    return {
        "episodes": len(episodes),
        "calls": int(calls),
        "input_tokens": int(tokens_in),
        "output_tokens": int(tokens_out),
        "cost_usd": round((tokens_in * price_in + tokens_out * price_out) / 1e6, 2),
    }


# -- report ------------------------------------------------------------------------------------
def _ci(values: Sequence[float], rng: np.random.Generator, n: int = 2000) -> list[float]:
    x = np.asarray(values, dtype=float)
    if len(x) == 0:
        return [float("nan"), float("nan")]
    means = x[rng.integers(0, len(x), size=(n, len(x)))].mean(axis=1)
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def _summary(values: Sequence[float], rng: np.random.Generator) -> dict[str, Any]:
    return {
        "n": len(values),
        "mean": float(np.mean(values)) if len(values) else None,
        "ci95": _ci(values, rng),
    }


Array = NDArray[np.float64]


def _normalized(
    r: Array, keep: Array, oracle: Array, rng: np.random.Generator, n: int = 2000
) -> dict[str, Any]:
    gap = float(np.mean(oracle - keep))
    if not len(r) or abs(gap) < 1e-12:
        return {"mean": None, "ci95": [float("nan"), float("nan")]}
    idx = rng.integers(0, len(r), size=(n, len(r)))
    num = (r[idx] - keep[idx]).mean(axis=1)
    den = (oracle[idx] - keep[idx]).mean(axis=1)
    ratios = num / np.where(np.abs(den) < 1e-12, np.nan, den)
    return {
        "mean": float(np.mean(r - keep) / gap),
        "ci95": [float(np.nanpercentile(ratios, 2.5)), float(np.nanpercentile(ratios, 97.5))],
    }


def _policy_row(
    records: Sequence[Mapping[str, Any]],
    keep: Array,
    oracle: Array,
    forecast: Array | None,
    rng: np.random.Generator,
) -> dict[str, Any]:
    r = np.array([float(x["return"]) for x in records])
    steps = [s for x in records for s in x["steps"]]
    regrets = [float(s["regret"]) for s in steps]
    tol = [1e-6 + 0.01 * abs(float(s["best"])) for s in steps]
    events: dict[str, float] = {}
    for x in records:
        for k, v in x.get("events", {}).items():
            events[k] = events.get(k, 0.0) + v / len(records)
    row: dict[str, Any] = {
        "episodes": len(records),
        "return": _summary(list(r), rng),
        "normalized": _normalized(r, keep, oracle, rng),
        "minus_keep": _summary(list(r - keep), rng),
        "minus_forecast": None if forecast is None else _summary(list(r - forecast), rng),
        "regret_per_decision": _summary(regrets, rng),
        "near_best_share": float(np.mean([g <= t for g, t in zip(regrets, tol, strict=True)]))
        if steps
        else None,
        "consequences_per_episode": sum(
            events.get(k, 0.0) for k in ("fired", "charged_at_end", "stockout")
        ),
        "averted_per_episode": events.get("cancelled", 0.0),
        "previews_per_episode": events.get("preview", 0.0),
        "events_per_episode": events,
    }
    if any(k in events for k in ("requested", "unanswered")):
        row["governance"] = {
            k: events.get(k, 0.0) for k in ("requested", "approved", "refused", "unanswered")
        }
        row["governance"]["refused_by"] = {
            k.partition(":")[2]: v for k, v in sorted(events.items()) if k.startswith("refused:")
        }
    if steps and "calls" in steps[0]:
        decisions = len(steps)
        row["protocol"] = {
            "decisions": decisions,
            "calls": sum(int(s["calls"]) for s in steps),
            "refusals_per_decision": sum(len(s["refusals"]) for s in steps) / decisions,
            "fallback_share": sum(bool(s["fallback"]) for s in steps) / decisions,
            "previews_per_decision": sum(len(s["previews"]) for s in steps) / decisions,
        }
    return row


def report(
    episodes: Sequence[Episode],
    references: Mapping[str, Mapping[str, Mapping[str, Any]]],
    model_records: Mapping[str, Mapping[str, Any]] | None = None,
    model: str | None = None,
    settings: Mapping[str, Any] | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
    seed: int = 0,
    checks: Checks | None = None,
) -> dict[str, Any]:
    """Model and references on the episodes the model completed (all episodes without a
    model). Requires the `keep` and `oracle` references. With `checks` (the spec's
    invariants and milestones), each policy is also graded (`checks.py`)."""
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
    forecast = (
        np.array([float(references["forecast"][i]["return"]) for i in ids])
        if "forecast" in references
        else None
    )
    table = {
        name: _policy_row(records, keep, oracle, forecast, rng)
        for name, records in policies.items()
        if records
    }
    scenarios: dict[str, dict[str, float]] = {}
    for name, records in policies.items():
        for x in records:
            scenarios.setdefault(str(x["scenario"]), {}).setdefault(name, 0.0)
        for sc in scenarios:
            chosen = [float(x["return"]) for x in records if x["scenario"] == sc]
            if chosen:
                scenarios[sc][name] = float(np.mean(chosen))
    usage: dict[str, Any] | None = None
    if model_records is not None:
        steps = [s for i in ids for s in model_records[i]["steps"]]
        tokens_in = sum(int(s.get("input_tokens", 0)) for s in steps)
        tokens_out = sum(int(s.get("output_tokens", 0)) for s in steps)
        stops: dict[str, int] = {}
        served: dict[str, int] = {}
        for s in steps:
            for x in s.get("stop_reasons", []):
                stops[str(x)] = stops.get(str(x), 0) + 1
            for x in s.get("served_by", []):
                served[str(x)] = served.get(str(x), 0) + 1
        cost = None
        if price_in is not None and price_out is not None:
            cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
        seconds = [float(model_records[i].get("seconds") or 0.0) for i in ids]
        usage = {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "cost_usd": cost,
            "stop_reasons": stops,
            "served_by": served,
            "median_seconds_per_episode": float(np.median(seconds)) if seconds else None,
        }
    out: dict[str, Any] = {
        "status": STATUS,
        "model": model,
        "settings": dict(settings or {}),
        "episodes": len(episodes),
        "graded": len(ids),
        "missing": len(episodes) - len(ids),
        "policies": table,
        "by_scenario": scenarios,
        "usage": usage,
    }
    if checks is not None and checks.active:
        out["checks"] = check_report(policies, references, ids, checks, rng)
    return out


def check_report(
    policies: Mapping[str, Sequence[Mapping[str, Any]]],
    references: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ids: Sequence[str],
    checks: Checks,
    rng: np.random.Generator,
) -> dict[str, Any]:
    """Invariants and milestones of every policy, graded against the graded returns of
    `keep` and `oracle` on the same episodes."""
    keep = [graded_return(references["keep"][i]) for i in ids]
    oracle = [graded_return(references["oracle"][i]) for i in ids]
    return {
        "rules": rules(checks),
        "policies": {
            name: check_row(records, keep, oracle, checks, rng)
            for name, records in policies.items()
            if records
        },
    }


NAMES = {
    "model": "modèle",
    "keep": "ne rien changer",
    "behaviour": "politique observée",
    "random": "aléatoire",
    "forecast": "planificateur par prévision (sans information privilégiée)",
    "oracle": "oracle (futur réalisé, information privilégiée)",
}


def _num(x: Any, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "—"
    return f"{float(x):,.{digits}f}".replace(",", " ").replace(".", ",")


def render_report(rep: Mapping[str, Any]) -> str:
    """Markdown report in French."""
    s = rep["settings"]
    lines = [
        f"# Évaluation sur épisodes — {rep.get('model') or 'politiques de référence'}",
        "",
        f"Statut : `{rep['status']}`. Épisodes notés : {rep['graded']} sur {rep['episodes']} "
        f"({rep['missing']} manquants). Longueur : {s.get('length', '?')} périodes ; horizon "
        f"du regret et des planificateurs : {s.get('regret_horizon', '?')} ; branches de "
        f"prévision : {s.get('samples', '?')}.",
        "",
        "| Politique | Retour moyen [IC 95 %] | Score normalisé | Écart à « ne rien changer » "
        "| Regret par décision | Décisions quasi optimales | Conséquences subies / ép. |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, row in rep["policies"].items():
        ret, norm, mk = row["return"], row["normalized"], row["minus_keep"]
        lines.append(
            f"| {NAMES.get(name, name)} | {_num(ret['mean'])} [{_num(ret['ci95'][0])} ; "
            f"{_num(ret['ci95'][1])}] | {_num(norm['mean'], 2)} [{_num(norm['ci95'][0], 2)} ; "
            f"{_num(norm['ci95'][1], 2)}] | {_num(mk['mean'])} [{_num(mk['ci95'][0])} ; "
            f"{_num(mk['ci95'][1])}] | {_num(row['regret_per_decision']['mean'])} | "
            f"{_num(100 * (row['near_best_share'] or 0), 0)} % | "
            f"{_num(row['consequences_per_episode'], 2)} |"
        )
    lines += [
        "",
        "Score normalisé : (R − R_garder) / (R_oracle − R_garder), 0 pour « ne rien changer », 1 "
        "pour l'oracle. Regret : meilleur retour contrefactuel sur l'horizon moins celui de "
        "l'action prise, sur le futur réalisé. Décision quasi optimale : regret ≤ 1 % du "
        "meilleur retour. Intervalles : bootstrap apparié sur les épisodes (mêmes graines pour "
        "toutes les politiques).",
    ]
    model = rep["policies"].get("model")
    if model is not None:
        mf = model.get("minus_forecast")
        lines += ["", "## Modèle"]
        if mf is not None:
            lines.append(
                f"- Écart au planificateur par prévision : {_num(mf['mean'])} "
                f"[{_num(mf['ci95'][0])} ; {_num(mf['ci95'][1])}]."
            )
        proto = model.get("protocol") or {}
        if proto:
            lines.append(
                f"- Protocole : {proto['calls']} appels pour {proto['decisions']} décisions ; "
                f"réponses refusées {_num(proto['refusals_per_decision'], 2)} par décision ; "
                f"repli sur « ne rien changer » {_num(100 * proto['fallback_share'], 1)} % ; "
                f"anticipations {_num(proto['previews_per_decision'], 2)} par décision."
            )
        u = rep.get("usage") or {}
        if u:
            lines.append(
                f"- Jetons : {u['input_tokens']} en entrée, {u['output_tokens']} en sortie ; "
                f"coût {_num(u['cost_usd'], 2)} USD ; arrêts {u['stop_reasons']} ; servi par "
                f"{u['served_by']}."
            )
    governed = {n: r["governance"] for n, r in rep["policies"].items() if r.get("governance")}
    if governed:
        why = {"condition": "condition", "quota": "quota", "chance": "hasard"}
        lines += [
            "",
            "## Gouvernance (par épisode)",
            "",
            "| Politique | Demandes | Accords | Refus | dont condition / quota / hasard "
            "| Sans réponse |",
            "|---|---|---|---|---|---|",
        ]
        for name in rep["policies"]:
            g = governed.get(name)
            if g is None:
                lines.append(f"| {NAMES.get(name, name)} | 0 | 0 | 0 | — | 0 |")
                continue
            split = " / ".join(_num(g["refused_by"].get(k, 0.0), 2) for k in why)
            lines.append(
                f"| {NAMES.get(name, name)} | {_num(g['requested'], 2)} | "
                f"{_num(g['approved'], 2)} | {_num(g['refused'], 2)} | {split} | "
                f"{_num(g['unanswered'], 2)} |"
            )
    if rep.get("checks"):
        lines += render_checks(rep["checks"]["policies"], NAMES, rep["checks"]["rules"])
    if rep["by_scenario"]:
        names = list(rep["policies"])
        lines += [
            "",
            "## Par scénario (retour moyen)",
            "",
            "| Scénario | " + " | ".join(NAMES.get(n, n).split(" (")[0] for n in names) + " |",
            "|---|" + "---|" * len(names),
        ]
        for sc, row in sorted(rep["by_scenario"].items()):
            lines.append(f"| {sc} | " + " | ".join(_num(row.get(n)) for n in names) + " |")
    return "\n".join(lines) + "\n"
