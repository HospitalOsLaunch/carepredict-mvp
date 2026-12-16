"""The simulator contract shared by every domain.

The post-training exports (`export.py`) only need this contract: an enterprise twin
(`TwinEnv`), the hospital twin (`adapters.hospital`) or any external simulator can produce
SDPO hints, preferences and trajectories once it implements it.

- `reset(seed)` returns the decision start;
- `step(state, action)` advances in place and returns the reward;
- `clone(state)` makes a branch that shares every exogenous draw (common random numbers),
  so return differences between branches are counterfactual effects;
- `render(state)` is what the student (the agent being trained) sees. Privileged
  information (counterfactual returns) never goes into it.

Optionally, `terminal_value(state)` values what a truncated window leaves behind (stock
bought but not yet sold, for instance); returns over a window add it at the window's end.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, TypeVar

S = TypeVar("S")


class Simulator(Protocol[S]):
    name: str

    def reset(self, seed: int) -> S: ...

    def legal_actions(self, state: S) -> list[int]: ...

    def action_label(self, action: int) -> str: ...

    def step(self, state: S, action: int) -> float: ...

    def clone(self, state: S) -> S: ...

    def done(self, state: S) -> bool: ...

    def render(self, state: S) -> str: ...

    def default_action(self, state: S) -> int: ...


def terminal_value(sim: Simulator[S], state: S) -> float:
    """The simulator's `terminal_value(state)` if it has one, else 0."""
    value = getattr(sim, "terminal_value", None)
    return float(value(state)) if callable(value) else 0.0


def rollout(
    sim: Simulator[S], state: S, policy: Callable[[S], int], steps: int | None = None
) -> float:
    """Return of `policy` from `state` (in place) for `steps` steps or until the end."""
    total, n = 0.0, 0
    while not sim.done(state) and (steps is None or n < steps):
        total += sim.step(state, policy(state))
        n += 1
    return total


def counterfactual_returns(
    sim: Simulator[S],
    state: S,
    horizon: int,
    continuation: Callable[[S], int] | None = None,
) -> dict[int, float]:
    """Return over `horizon` steps of each legal action at `state`, followed by the
    continuation policy (the simulator's default action by default), plus the terminal value
    left at the window's end."""
    follow = continuation or sim.default_action
    out: dict[int, float] = {}
    for action in sim.legal_actions(state):
        branch = sim.clone(state)
        total = sim.step(branch, action)
        total += rollout(sim, branch, follow, horizon - 1)
        out[action] = total + terminal_value(sim, branch)
    return out
