"""Grading with invariants and milestones (spec section `checks`).

The environment evaluates the invariants and milestones on its event log while the episode
runs (`EventTwinEnv.check_summary`): violations per invariant, penalties, failure, the period
each milestone was reached. This module turns those summaries into episode grades and report
tables, shared by the episode evaluation, the multi-agent evaluation and the export. The
same rules ship as a standalone grader (`GRADER_SOURCE`, exported as `episode_grader.py`)
for labs that play the episodes on their own infrastructure through the server.

Episode grade, in [0, 1]:

- 0 when a fatal invariant was broken;
- otherwise (w_r · s_r + w_m · s_m) / (w_r + w_m), where s_r is the graded return normalized
  between "change nothing" (0) and the oracle (1) on the same episode, clipped to [0, 1],
  and s_m the milestone score: the credit of the milestones reached over the total credit
  (w_m = 0 without milestones).

The graded return deducts every penalty once: it is the return itself when penalties are
charged to the reward, the return minus the penalties otherwise. Normalizing by the episode's
own references makes grades comparable across episodes of very different scale; clipping
keeps one lucky episode from outweighing the others.

The exported grader recomputes everything from the raw counts (violations per invariant,
milestones reached) and the task's own definitions, so it trusts no score computed elsewhere.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

import numpy as np

from .spec import Checks

STATUS = "PROTOTYPE_UNVALIDATED"

GRADER_SOURCE = r'''
import math


def _score(value, low, high):
    """`value` normalized between `low` (0) and `high` (1), clipped to [0, 1]."""
    if not all(math.isfinite(x) for x in (value, low, high)):
        return 0.0
    tol = 1e-9 * max(1.0, abs(low), abs(high))
    if high - low <= tol:
        return 1.0 if value >= low - tol else 0.0
    return min(1.0, max(0.0, (value - low) / (high - low)))


def combine(failed, graded, keep, oracle, milestone_score, return_weight, milestone_weight):
    """The episode grade from its parts (see the module docstring of causaltwin.checks)."""
    if failed:
        return 0.0
    score = _score(float(graded), float(keep), max(float(oracle), float(keep)))
    w_r = max(float(return_weight), 0.0)
    w_m = max(float(milestone_weight), 0.0) if milestone_score is not None else 0.0
    if w_r + w_m <= 0:
        return 0.0
    return (w_r * score + w_m * (milestone_score or 0.0)) / (w_r + w_m)


def episode_parts(result, task):
    """Failure, penalties, graded return, scores and grade of one episode.

    `result`: what the environment reports at the end of the episode (`checks` of the
    server's final step or of /close): `return`, `violations` per invariant, `milestones`
    (the period each was reached, null if not). `task`: one line of episode_tasks.jsonl."""
    rules = task["checks"]
    violations = result.get("violations") or {}
    reached = result.get("milestones") or {}
    count = {x["name"]: max(int(violations.get(x["name"], 0)), 0) for x in rules["invariants"]}
    failed = any(count[x["name"]] > 0 for x in rules["invariants"] if x.get("fatal"))
    penalty = sum(count[x["name"]] * float(x.get("penalty", 0.0)) for x in rules["invariants"])
    value = float(result["return"])
    graded = value if rules.get("in_reward", True) else value - penalty
    credits = {x["name"]: float(x.get("credit", 1.0)) for x in rules["milestones"]}
    total = sum(credits.values())
    got = sum(c for name, c in credits.items() if reached.get(name) is not None)
    milestone_score = got / total if total > 0 else None
    keep, oracle = float(task["references"]["keep"]), float(task["references"]["oracle"])
    grade = combine(
        failed,
        graded,
        keep,
        oracle,
        milestone_score,
        rules.get("return_weight", 1.0),
        rules.get("milestone_weight", 1.0),
    )
    return {
        "failed": failed,
        "penalty": penalty,
        "graded_return": graded,
        "return_score": _score(graded, keep, max(oracle, keep)),
        "milestone_score": milestone_score,
        "grade": grade,
    }


def grade_episode(result, task):
    """The episode grade in [0, 1]."""
    return episode_parts(result, task)["grade"]
'''


def load_grader() -> dict[str, Any]:
    """The grader's functions, executed from the same source as the exported file."""
    namespace: dict[str, Any] = {}
    exec(compile(GRADER_SOURCE, "causaltwin_episode_grader", "exec"), namespace)  # noqa: S102
    return namespace


_GRADER = load_grader()


def rules(checks: Checks) -> dict[str, Any]:
    """The checks as the grader reads them (`task["checks"]`)."""
    return asdict(checks)


def grade(summary: Mapping[str, Any], keep: float, oracle: float, checks: Checks) -> float:
    """The grade of an episode summary (`check_summary`), given the graded returns of the
    references on the same episode."""
    task = {"checks": rules(checks), "references": {"keep": keep, "oracle": oracle}}
    return float(_GRADER["grade_episode"](summary, task))


def graded_return(record: Mapping[str, Any]) -> float:
    """The graded return of an episode record (its return without checks)."""
    checks = record.get("checks")
    return float(checks["graded_return"] if checks else record["return"])


def _mean_ci(values: Sequence[float], rng: np.random.Generator, n: int = 2000) -> dict[str, Any]:
    x = np.asarray(values, dtype=float)
    if len(x) == 0:
        return {"mean": None, "ci95": [float("nan"), float("nan")]}
    means = x[rng.integers(0, len(x), size=(n, len(x)))].mean(axis=1)
    return {
        "mean": float(np.mean(x)),
        "ci95": [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))],
    }


def check_row(
    records: Sequence[Mapping[str, Any]],
    keep: Sequence[float],
    oracle: Sequence[float],
    checks: Checks,
    rng: np.random.Generator,
) -> dict[str, Any] | None:
    """Invariants and milestones of one policy over its episodes (None without checks).
    `keep` and `oracle`: the references' graded returns on the same episodes, in order."""
    summaries = [r.get("checks") for r in records]
    if not summaries or any(s is None for s in summaries):
        return None
    done = [s for s in summaries if s is not None]
    n = len(done)
    grades = [grade(s, k, o, checks) for s, k, o in zip(done, keep, oracle, strict=True)]
    scores = [float(s["milestone_score"]) for s in done if s.get("milestone_score") is not None]
    return {
        "episodes": n,
        "grade": _mean_ci(grades, rng),
        "graded_return": _mean_ci([float(s["graded_return"]) for s in done], rng),
        "failure_rate": sum(bool(s["failed"]) for s in done) / n,
        "penalty": sum(float(s["penalty"]) for s in done) / n,
        "violations": {
            x.name: sum(int(s["violations"].get(x.name, 0)) for s in done) / n
            for x in checks.invariants
        },
        "milestones": {
            m.name: sum(s["milestones"].get(m.name) is not None for s in done) / n
            for m in checks.milestones
        },
        "milestone_score": _mean_ci(scores, rng) if scores else None,
    }


def _num(x: Any, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "—"
    return f"{float(x):,.{digits}f}".replace(",", " ").replace(".", ",")


def render_checks(
    rows: Mapping[str, Mapping[str, Any] | None], names: Mapping[str, str], rules: Mapping[str, Any]
) -> list[str]:
    """French report section: grades, then violations per invariant and milestones reached.
    `rules`: the checks as the grader reads them (`rules()`)."""
    shown = {k: v for k, v in rows.items() if v is not None}
    if not shown:
        return []
    invariants, milestones = rules["invariants"], rules["milestones"]
    penalties = "comprises dans le retour" if rules["in_reward"] else "déduites du retour"
    lines = [
        "",
        "## Invariants et jalons",
        "",
        "| Politique | Note [IC 95 %] | Retour noté | Épisodes échoués | Pénalités / ép. "
        "| Score des jalons |",
        "|---|---|---|---|---|---|",
    ]
    for name, row in shown.items():
        g, r, m = row["grade"], row["graded_return"], row["milestone_score"]
        lines.append(
            f"| {names.get(name, name)} | {_num(g['mean'], 2)} [{_num(g['ci95'][0], 2)} ; "
            f"{_num(g['ci95'][1], 2)}] | {_num(r['mean'])} | "
            f"{_num(100 * row['failure_rate'], 0)} % | {_num(row['penalty'])} | "
            f"{_num(m['mean'], 2) if m else '—'} |"
        )
    lines += [
        "",
        "Note d'épisode : 0 si un invariant éliminatoire est enfreint, sinon moyenne pondérée "
        f"(retour {_num(rules['return_weight'], 1)}, jalons {_num(rules['milestone_weight'], 1)}) "
        "du retour noté normalisé entre « ne rien changer » (0) et l'oracle (1), borné à "
        "[0, 1], et du score des jalons (crédit atteint / crédit total). Retour noté : "
        f"pénalités {penalties}.",
    ]
    if invariants:
        heads = [x["name"] + (" (éliminatoire)" if x["fatal"] else "") for x in invariants]
        lines += [
            "",
            "Infractions par épisode :",
            "",
            "| Politique | " + " | ".join(heads) + " |",
            "|---|" + "---|" * len(heads),
        ]
        for name, row in shown.items():
            cells = " | ".join(_num(row["violations"][x["name"]], 2) for x in invariants)
            lines.append(f"| {names.get(name, name)} | {cells} |")
    if milestones:
        heads = [m["name"] + (f" (période {m['by']})" if m["by"] else "") for m in milestones]
        lines += [
            "",
            "Jalons atteints (part des épisodes) :",
            "",
            "| Politique | " + " | ".join(heads) + " |",
            "|---|" + "---|" * len(heads),
        ]
        for name, row in shown.items():
            cells = " | ".join(
                f"{_num(100 * row['milestones'][m['name']], 0)} %" for m in milestones
            )
            lines.append(f"| {names.get(name, name)} | {cells} |")
    return lines


def reference_summaries(env: Any, seed: int, plan_horizon: int) -> dict[str, dict[str, Any]]:
    """ "Change nothing" and the oracle played to the end of episode `seed`: their check
    summaries, whose graded returns are the grade's 0 and 1 on that episode (without
    invariants or milestones, the return alone)."""
    from .episodes import reference_agent  # local: episodes imports export

    refs: dict[str, dict[str, Any]] = {}
    for name, horizon in (("keep", 1), ("oracle", plan_horizon)):
        state = env.reset(seed)
        agent = reference_agent(name, horizon, 1)(env, seed)
        while not env.done(state):
            env.step(state, agent(env, state, []).action)
        summarize = getattr(env, "check_summary", None)
        summary = summarize(state) if summarize is not None else None
        refs[name] = summary or {"return": state.total, "graded_return": state.total}
    return refs


def episode_tasks(
    env: Any, n: int, plan_horizon: int, rng: np.random.Generator, meta: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """`n` gradable episodes for labs: the seed to reset the environment with, the
    instructions, the checks as the grader reads them and the graded returns of "change
    nothing" and of the oracle on that very episode (the grade's 0 and 1)."""
    from .episodes import system_prompt  # local: episodes imports export

    out: list[dict[str, Any]] = []
    for k in range(n):
        seed = int(rng.integers(2**31))
        refs = reference_summaries(env, seed, plan_horizon)
        start = env.reset(seed)
        out.append(
            {
                "id": f"task-{k}",
                "group": f"task-{k}",
                "status": STATUS,
                **meta,
                "seed": seed,
                "periods": env.horizon,
                "prompt": system_prompt(env, start),
                "checks": rules(env.checks),
                "references": {
                    "keep": refs["keep"]["graded_return"],
                    "oracle": refs["oracle"]["graded_return"],
                },
                "reference_checks": refs,
            }
        )
    return out


__all__ = [
    "GRADER_SOURCE",
    "STATUS",
    "check_row",
    "episode_tasks",
    "grade",
    "graded_return",
    "load_grader",
    "reference_summaries",
    "render_checks",
    "rules",
]
