"""Resource trajectory summaries. Background requests never enter ward patient counts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from .scenario_contract import ScenarioRequest


@dataclass(frozen=True)
class Use:
    asset: str
    start: float
    end: float
    inherited: bool = False


class ResourcePaths:
    def __init__(self, req: ScenarioRequest, protected: dict[str, list[tuple[float, float]]]):
        inventory = req.shared_resources
        assert inventory
        self.samples = req.samples
        self.lag = req.origin.lag_minutes
        self.times = self.lag + 30 * np.arange(1, req.steps + 1)
        self.assets = {a.id: a.kind for a in inventory.assets}
        # Just before each boundary, consistent with census departures in [decision, t).
        self.blocked = {a: np.zeros(req.steps, dtype=bool) for a in self.assets}
        self.usable = {}
        for asset, windows in protected.items():
            for start, end in windows:
                self.blocked[asset] |= (start < self.times) & (self.times <= end)
            self.usable[asset] = (windows[-1][1] if windows else 0.0) < self.times
        self.kinds = sorted(set(self.assets.values()))
        self.resource = {k: np.zeros((req.steps, 5)) for k in self.kinds}
        self.external = np.zeros((req.steps, 3))

    def observe(self, uses: list[Use], background: list[tuple[float, float, bool]]) -> None:
        times = self.times
        # Count completed releases in [decision, t). An asset may turn over repeatedly.
        busy = {a: mask.copy() for a, mask in self.blocked.items()}
        releases = {k: np.zeros(len(times)) for k in self.kinds}
        starts = {k: np.zeros(len(times)) for k in self.kinds}
        for use in uses:
            if use.start >= times[-1] or use.end < self.lag:
                continue
            if not use.inherited and use.start >= self.lag:
                starts[self.assets[use.asset]] += use.start < times
            busy[use.asset] |= (use.start < times) & (times <= use.end)
            if use.end >= self.lag:
                releases[self.assets[use.asset]] += use.end < times
        for kind in self.kinds:
            free = np.zeros(len(times))
            dispatchable = np.zeros(len(times))
            for asset, k in self.assets.items():
                if k != kind:
                    continue
                free += ~busy[asset]
                dispatchable += (~busy[asset]) & self.usable[asset]
            self.resource[kind] += np.stack(
                (free, dispatchable, dispatchable == 0, releases[kind], starts[kind]), axis=1
            )
        for arrival, start, inherited in background:
            if arrival >= times[-1] or start < self.lag:
                continue
            if not inherited:
                self.external[:, 0] += (arrival >= self.lag) & (arrival < times)
            self.external[:, 1] += (arrival < times) & (times <= start)
            self.external[:, 2] += np.maximum(
                0.0, np.minimum(times, start) - max(self.lag, arrival)
            )

    def report(self, reference: ResourcePaths) -> list[dict[str, Any]]:
        rows = []
        for i in range(len(self.times)):
            resources = {}
            for kind in self.kinds:
                free, usable, none, releases, starts = self.resource[kind][i] / self.samples
                resources[kind] = {
                    "mean_free": float(free),
                    "mean_usable": float(usable),
                    "probability_none_usable": float(none),
                    "mean_releases": float(releases),
                    "mean_starts": float(starts),
                }
            arrivals, waiting, wait = self.external[i] / self.samples
            ref = reference.external[i, 2] / reference.samples
            rows.append(
                {
                    "resources": resources,
                    "external_arrivals": float(arrivals),
                    "external_waiting": float(waiting),
                    "external_wait_minutes": float(wait),
                    "external_added_wait_minutes": float(wait - ref),
                }
            )
        return rows
