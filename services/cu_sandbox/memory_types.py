"""Public, synthetic navigation facts that the worker may pass to a planner."""

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkerMemory:
    goal: str
    system: str | None
    history: tuple[str, ...]
