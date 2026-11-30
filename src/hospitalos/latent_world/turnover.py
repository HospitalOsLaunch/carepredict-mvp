"""Non-preemptive cleaning of released beds by a finite shared team pool."""

from __future__ import annotations

from collections import deque
from heapq import heapify, heappop, heappush

import numpy as np
from numpy.typing import NDArray

from .scenario_contract import BedTurnover, CleaningPriority

Array = NDArray[np.float64]


class CleaningQueue:
    """One sampled future. Times are minutes from the observed bed census."""

    def __init__(self, snapshot: BedTurnover, units: tuple[str, ...]):
        self.teams = snapshot.teams
        self.duration = [snapshot.service_minutes[u] for u in units]
        self.waiting: list[deque[float]] = [deque() for _ in units]
        self.active: list[tuple[float, int]] = []
        self.blocked = np.zeros(len(units))
        self.at = 0.0
        p = snapshot.confirmed_priority
        self.confirmed = units.index(p.unit_id) if p else None
        self.confirmed_window = (
            (
                (p.start_at - snapshot.observed_at).total_seconds() / 60,
                (p.end_at - snapshot.observed_at).total_seconds() / 60,
            )
            if p
            else (0.0, 0.0)
        )
        for job in sorted(snapshot.jobs, key=lambda j: (j.dirty_since, j.unit_id, j.bed_id)):
            unit = units.index(job.unit_id)
            self.blocked[unit] += 1
            if job.expected_ready_at is not None:
                self.active.append(
                    ((job.expected_ready_at - snapshot.observed_at).total_seconds() / 60, unit)
                )
            else:
                self.waiting[unit].append(
                    (job.dirty_since - snapshot.observed_at).total_seconds() / 60
                )
        heapify(self.active)

    def advance(
        self, stop: float, exits: Array, priority: int | None, window: tuple[float, float]
    ) -> None:
        # At a boundary, complete existing work first. Newly reported exits join at
        # that boundary and can start service in the next interval, never before exit.
        clock = self.at
        while clock < stop:
            preferred = (
                priority
                if window[0] <= clock < window[1]
                else self.confirmed
                if self.confirmed_window[0] <= clock < self.confirmed_window[1]
                else None
            )
            while len(self.active) < self.teams:
                if preferred is not None and self.waiting[preferred]:
                    unit = preferred
                else:
                    eligible = ((q[0], i) for i, q in enumerate(self.waiting) if q)
                    oldest = min(eligible, default=None)
                    if oldest is None:
                        break
                    _, unit = oldest
                self.waiting[unit].popleft()
                heappush(self.active, (clock + self.duration[unit], unit))
            if not self.active or self.active[0][0] > stop:
                break
            clock = self.active[0][0]
            while self.active and self.active[0][0] <= clock:
                _, unit = heappop(self.active)
                self.blocked[unit] -= 1
        for index in np.flatnonzero(exits):
            unit = int(index)
            count = int(exits[unit])
            self.waiting[unit].extend([stop] * count)
            self.blocked[unit] += count
        self.at = stop


class TurnoverPaths:
    def __init__(
        self,
        snapshot: BedTurnover,
        units: tuple[str, ...],
        samples: int,
        priority: CleaningPriority | None,
        lag: float,
    ):
        self.paths = [CleaningQueue(snapshot, units) for _ in range(samples)]
        self.preferred = units.index(priority.unit_id) if priority is not None else None
        self.window = (lag + priority.start_min, lag + priority.end_min) if priority else (0.0, 0.0)

    def advance(self, until: float, exits: Array) -> Array:
        for path, row in zip(self.paths, exits, strict=True):
            path.advance(until, row, self.preferred, self.window)
        return np.stack([p.blocked for p in self.paths])
