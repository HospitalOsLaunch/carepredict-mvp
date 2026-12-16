"""Agentic interface: function-calling schema, tool-call parsing, multi-turn episodes.

The twin is exposed to an agent as one function, `set_levers`, whose parameters are the
levers with their allowed levels (JSON Schema enums). The same schema serves:

- live interaction (the HTTP server, `server.py`);
- multi-turn training episodes in the chat format with tool calls, where the expert acts
  with a rollout planner (the action with the best counterfactual return over the
  planning horizon, then the default action), and the default policy's return on the same
  seed is recorded for comparison.

The message layout follows the widely used chat-completions convention (assistant
`tool_calls`, `tool` messages with `tool_call_id`); check the current documentation of the
fine-tuning provider before uploading.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

import numpy as np

from .env import TwinEnv, _num
from .protocol import Simulator, counterfactual_returns

S = TypeVar("S")
TOOL_NAME = "set_levers"
STATUS = "PROTOTYPE_UNVALIDATED"


def tool_schema(sim: Simulator[Any]) -> dict[str, Any]:
    """Function-calling schema of the decision tool."""
    if isinstance(sim, TwinEnv):
        properties: dict[str, Any] = {}
        for a in sim.actions:
            var = sim.spec.variable(a)
            prop: dict[str, Any] = {
                "type": "number",
                "enum": [_num(x) for x in sim.levels[a]],
            }
            desc = var.description or a
            if var.unit:
                desc += f" ({var.unit})"
            prop["description"] = desc
            properties[a] = prop
        parameters = {
            "type": "object",
            "properties": properties,
            "required": list(sim.actions),
            "additionalProperties": False,
        }
        description = (
            f"Set the levers of {sim.name} for the current period. Every lever must be given; "
            "its default level means 'change nothing'."
        )
    else:
        labels = [sim.action_label(a) for a in range(_n_actions(sim))]
        parameters = {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": labels}},
            "required": ["action"],
            "additionalProperties": False,
        }
        description = f"Choose the action of {sim.name} for the current decision."
    return {
        "type": "function",
        "function": {"name": TOOL_NAME, "description": description, "parameters": parameters},
    }


def _n_actions(sim: Simulator[Any]) -> int:
    state = sim.reset(0)
    return len(sim.legal_actions(state))


def tool_arguments(sim: Simulator[Any], action: int) -> dict[str, Any]:
    if isinstance(sim, TwinEnv):
        return {a: _num(v) for a, v in sim.action_table[action].items()}
    return {"action": sim.action_label(action)}


def parse_tool_call(
    sim: Simulator[Any], call: Mapping[str, Any] | str, state: Any | None = None
) -> int:
    """Action index from a tool call: `{"name", "arguments"}`, a chat-completions tool call
    `{"id", "type", "function": {...}}`, or the arguments object itself (dict or JSON). With
    a state, a lever left out keeps its current level."""
    data: Any = json.loads(call) if isinstance(call, str) else call
    if not isinstance(data, Mapping):
        raise ValueError("a tool call must be a JSON object")
    if "function" in data:
        data = data["function"]
    if "name" in data and data["name"] != TOOL_NAME:
        raise ValueError(f"unknown tool {data['name']!r}")
    args: Any = data.get("arguments", data) if "name" in data else data
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, Mapping):
        raise ValueError("tool arguments must be a JSON object")
    if isinstance(sim, TwinEnv):
        unknown = set(args) - set(sim.actions)
        if unknown:
            raise ValueError(f"unknown levers {sorted(unknown)}")
        levels = {k: float(v) for k, v in args.items()}
        return sim.action_index(levels, sim.keep_levels(state))
    label = str(args.get("action", ""))
    for a in range(_n_actions(sim)):
        if sim.action_label(a) == label:
            return a
    raise ValueError(f"unknown action {label!r}")


def planner_policy(sim: Simulator[S], horizon: int) -> Callable[[S], int]:
    """Expert: best counterfactual return over `horizon` steps, default action after."""

    def policy(state: S) -> int:
        returns = counterfactual_returns(sim, state, horizon, sim.default_action)
        return max(returns, key=lambda a: returns[a])

    return policy


def _system(sim: Simulator[Any], lang: str) -> str:
    objective = ""
    if isinstance(sim, TwinEnv):
        terms = " + ".join(
            f"{t.weight:g}·{'×'.join(t.variables)}" for t in sim.spec.objective.terms
        )
        objective = f" Objective per period: {terms}, minus lever costs."
        if lang == "fr":
            objective = f" Objectif par période : {terms}, moins le coût des leviers."
    if lang == "fr":
        return (
            f"Tu pilotes « {sim.name} » dans un jumeau numérique causal (statut {STATUS}). "
            f"À chaque période, appelle une fois l'outil {TOOL_NAME}.{objective} Les "
            "corrélations passées des données ne sont pas des effets causaux."
        )
    return (
        f"You operate '{sim.name}' in a causal digital twin (status {STATUS}). At each "
        f"period, call the tool {TOOL_NAME} once.{objective} Past correlations in the data "
        "are not causal effects."
    )


def chat_episodes(
    sim: Simulator[S],
    n_episodes: int,
    plan_horizon: int,
    rng: np.random.Generator,
    lang: str = "en",
    meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Multi-turn episodes: observation, tool call by the planner expert, tool result with
    the reward and the next observation, until the end of the episode."""
    expert = planner_policy(sim, plan_horizon)
    schema = tool_schema(sim)
    out: list[dict[str, Any]] = []
    for ep in range(n_episodes):
        seed = int(rng.integers(2**31))
        state = sim.reset(seed)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system(sim, lang)},
            {"role": "user", "content": sim.render(state)},
        ]
        total, t = 0.0, 0
        while not sim.done(state):
            action = expert(state)
            call_id = f"c{ep % 10000:04d}{t % 10000:04d}"  # 9 alphanumeric characters
            messages.append(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": TOOL_NAME,
                                "arguments": json.dumps(tool_arguments(sim, action)),
                            },
                        }
                    ],
                }
            )
            reward = sim.step(state, action)
            total += reward
            done = sim.done(state)
            result = {
                "reward": round(reward, 6),
                "done": done,
                "next_observation": None if done else sim.render(state),
            }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
            t += 1
        closing = (
            f"Épisode terminé : récompense totale {total:.4g} sur {t} périodes."
            if lang == "fr"
            else f"Episode finished: total reward {total:.4g} over {t} periods."
        )
        messages.append({"role": "assistant", "content": closing})
        baseline_state = sim.reset(seed)
        baseline = 0.0
        while not sim.done(baseline_state):
            baseline += sim.step(baseline_state, sim.default_action(baseline_state))
        out.append(
            {
                "id": f"{sim.name}-episode-{ep}",
                "messages": messages,
                "tools": [schema],
                "seed": seed,
                "expert": f"rollout planner (horizon {plan_horizon}, default continuation)",
                "return_expert": total,
                "return_default": baseline,
                "advantage_vs_default": total - baseline,
                "status": STATUS,
                **(dict(meta) if meta else {}),
            }
        )
    return out
