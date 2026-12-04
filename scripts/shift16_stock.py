"""Conditional physical stocks for the three-ward synthetic replay.

The observed census, age-indexed admissions and dirty counts are aggregate.
Identities of departures and current service starts are imputed, never taken
from the evaluator. Keep the original absolute calendar for every branch.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from hospitalos.latent_world.departures import opening_minutes, stay_parameters
from hospitalos.latent_world.residual_delays import remaining_quantile
from hospitalos.latent_world.resource_queue import allocate
from hospitalos.latent_world.scenario_contract import CleaningPriority, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, ScenarioTape
from scripts.latent_residual_fit import Policy
from scripts.latent_resource_training_data import Plan
from scripts.regime_replay import Replay

Job = tuple[float, int]
Queue = tuple[tuple[Job, ...], tuple[Job, ...]]
Window = tuple[int, float, float]


def _pick(wait: list[Job], preferred: int) -> int:
    return next((j for j, (_, u) in enumerate(wait) if u == preferred), 0)


@dataclass
class _Conditional:
    req: ScenarioRequest
    physical: Policy
    tape: ScenarioTape


class Stocks:
    @classmethod
    def from_tape(cls, req: ScenarioRequest, physical: Policy, tape: ScenarioTape) -> Stocks:
        """For nonempty prefixes the allocation is conditional on survivors."""
        return cls(_Conditional(req, physical, tape))

    def __init__(self, runner: Replay | _Conditional):
        self.runner = runner
        req = runner.req
        self.req = req
        self.units = tuple(w.id for w in req.origin.wards)
        t = req.bed_turnover
        if len(self.units) != 3 or t is None or req.delay_learning is not None:
            raise ValueError("Require three wards and fixed cleaning service")
        self.teams = t.teams
        self.duration = tuple(t.service_minutes[u] for u in self.units)
        p = t.confirmed_priority
        self.inherited = (
            (
                self.units.index(p.unit_id),
                (p.start_at - req.origin.at).total_seconds() / 60,
                (p.end_at - req.origin.at).total_seconds() / 60,
            )
            if p
            else (-1, 0.0, 0.0)
        )
        wait = []
        busy = []
        for job in t.jobs:
            u = self.units.index(job.unit_id)
            if job.expected_ready_at is not None:
                busy.append(((job.expected_ready_at - req.origin.at).total_seconds() / 60, u))
            else:
                wait.append(((job.dirty_since - req.origin.at).total_seconds() / 60, u))
        self.initial = (tuple(sorted(wait)), tuple(sorted(busy)))
        self.stays = {s.id: self.units.index(s.unit_id) for s in req.stays}
        self.floor = {b.stay_id: opening_minutes(req, b, ()) for b in req.departure_bookings}
        self.unbooked = [s for s in req.stays if s.id not in self.floor]
        self.by_unit = [[s.id for s in self.unbooked if s.unit_id == u] for u in self.units]
        self.base = max(w.beds for w in req.origin.wards) + 1
        self._step = lru_cache(maxsize=4096)(self._transition)
        self._calendar = lru_cache(maxsize=512)(self._bookings)
        self._ordinary = lru_cache(maxsize=32)(self._residual)

    def _window(self, p: CleaningPriority | None) -> Window:
        return (
            (self.units.index(p.unit_id), float(p.start_min), float(p.end_min))
            if p
            else (-1, 0.0, 0.0)
        )

    def _priority(self, w: Window, at: float) -> int:
        if w[1] <= at < w[2]:
            return w[0]
        a, b, c = self.inherited
        return a if b <= at < c else -1

    def _transition(
        self, state: Queue, w: Window, h: int, n0: int, n1: int, n2: int
    ) -> tuple[Queue, tuple[int, int, int]]:
        """Same event ordering as CleaningQueue.advance for deterministic durations."""
        wait, busy = map(list, state)
        now = float(h * 30)
        stop = now + 30
        while now < stop:
            while wait and len(busy) < self.teams:
                _, u = wait.pop(_pick(wait, self._priority(w, now)))
                busy.append((now + self.duration[u], u))
            if not busy:
                break
            now = min(busy)[0]
            if now > stop:
                break
            busy = [x for x in busy if x[0] > now]
        for u, n in enumerate((n0, n1, n2)):
            wait.extend([(stop, u)] * n)
        units = [u for _, u in wait + busy]
        return (tuple(wait), tuple(sorted(busy))), (units.count(0), units.count(1), units.count(2))

    def _reconcile(self, state: Queue, row: Array, stop: float) -> Queue:
        """A count innovation reveals completions, but not their order or times.

        Preserve known release times. Attribute observed completions to active
        jobs first, then FIFO. Give no service credit to unobserved starts until
        the receipt boundary. This conservative imputation can delay a forecast.
        """
        wait, busy = map(list, state)
        # Only the initial calendar contains externally dated engagements.
        protected = [job for job in self.initial[1] if job[0] > stop]
        for job in protected:
            busy.remove(job)
        completed_waiting = False
        for u in range(3):
            wait.extend([(stop, u)] * int(row[u, 5]))
            remaining = int(row[u, 6]) - sum(v == u for _, v in protected)
            if remaining < 0:
                raise ValueError("Observed completion precedes a known team release")
            completed = sum(v == u for _, v in wait + busy) - remaining
            if completed < 0:
                raise ValueError("More dirty beds than prior stock and exits")
            for jobs in (busy, wait):
                for job in jobs.copy():
                    if completed and job[1] == u:
                        jobs.remove(job)
                        completed -= 1
                        completed_waiting |= jobs is wait

        if completed_waiting:
            if sum(t >= stop for t, _ in self.initial[1]) >= self.teams:
                raise ValueError("No team could have completed a waiting job")
            # A waiting completion proves at least one team was free. If all
            # are still assigned, one *inferred* start was wrong. Return that
            # job to the queue, ahead of the newly reported exits.
            if len(protected) + len(busy) == self.teams:
                _, u = busy.pop()
                wait.append((stop - 30, u))
                wait.sort()
        active = protected + [(max(t, stop + 1), u) for t, u in busy]
        return tuple(wait), tuple(sorted(active))

    def _reconstruct(self, prefix: Array, w: Window) -> Queue:
        """Replay the same dated event clock as the forecast, one receipt at a time."""
        state = self.initial
        for h, row in enumerate(prefix):
            exits = row[:, 5]
            expected, counts = self._step(state, w, h, int(exits[0]), int(exits[1]), int(exits[2]))
            if np.array_equal(counts, row[:, 6]):
                state = expected
            else:
                state = self._reconcile(state, row, float((h + 1) * 30))
        return state

    def _cleaner(self, plans: list[Plan], prefix: Array) -> Callable[[int, Array], Array]:
        windows = [self._window(p.cleaning) for p in plans]
        queue = self._reconstruct(prefix, windows[0])
        # Group identical histories. A single integer key combines prior queue
        # index and three bounded exit counts. No queue mutates across branches.
        choices = list(dict.fromkeys(windows))
        states = [(queue, w) for w in choices]
        groups = np.tile([choices.index(w) for w in windows], 3 * self.req.samples)
        tick = len(prefix)
        base = self.base

        def clean(h: int, exits: Array) -> Array:
            nonlocal states, groups, tick
            if h != tick or exits.shape != (3, self.req.samples, len(plans), 3):
                raise ValueError("Wrong cleaning step or shape")
            tick += 1
            x = exits.reshape(-1, 3).astype(np.int64)
            if x.min() < 0 or x.max() >= base:
                raise ValueError("Invalid exit count")
            keys = ((groups * base + x[:, 0]) * base + x[:, 1]) * base + x[:, 2]
            unique, inv = np.unique(keys, return_inverse=True)
            next_states = []
            counts = []
            for key in unique.tolist():
                k, c = divmod(key, base)
                k, b = divmod(k, base)
                k, a = divmod(k, base)
                old, w = states[k]
                new, blocked = self._step(old, w, h, a, b, c)
                next_states.append((new, w))
                counts.append(blocked)
            states = next_states
            groups = inv.reshape(-1)
            return np.asarray(np.asarray(counts, dtype=float)[groups].reshape(exits.shape))

        return clean

    def _survivors(self, prefix: Array) -> tuple[set[str], Array]:
        """Match exits to eligible bookings first, then unbooked census, then FIFO cohorts.

        Eligibility and ordering use only known slot floors and stable IDs,
        so later random draws cannot rewrite old matches. No newly admitted
        patient can leave during the same half-hour.
        """
        order = sorted(self.floor, key=lambda k: (self.floor[k], k))
        remaining = set(self.stays)
        cohorts = prefix[..., 4].copy()
        for h, row in enumerate(prefix):
            for u in range(3):
                n = int(row[u, 5])
                if not n:
                    continue
                candidates = [
                    k for k in order if self.stays[k] == u and self.floor[k] < 30 * (h + 1)
                ]
                for k in candidates + self.by_unit[u]:
                    if n and k in remaining:
                        remaining.remove(k)
                        n -= 1
                for i in range(h):
                    if not n:
                        break
                    count = min(n, int(cohorts[i, u]))
                    cohorts[i, u] -= count
                    n -= count
                if n:
                    raise ValueError("No eligible census or earlier admission for observed exit")
        census = np.bincount([self.stays[k] for k in remaining], minlength=3)
        if not np.array_equal(census + cohorts.sum(0), prefix[-1, :, 1]):
            raise ValueError("Reconstructed survivors disagree with observed census")
        return remaining, cohorts

    def _residual(self, t: int) -> dict[str, Array]:
        req = self.req
        rng = np.random.default_rng([req.seed, 1603, t])
        result = {}
        for s in self.unbooked:
            age = (req.origin.at - s.admitted_at).total_seconds() / 3600 + t * 0.5
            params = stay_parameters(s, np.asarray(self.runner.physical.weights["stay"]))
            result[s.id] = remaining_quantile(age, *params, rng.random(req.samples)) * 60 + t * 30
        return result

    def _bookings(self, t: int, priority: str | None, live: frozenset[str]) -> dict[str, Array]:
        """Reserve capacity conservatively when actual allocation IDs are unknown.

        Keep the original calendar, protected asset blocks and all competing
        jobs. A completed booking can still consume simulated capacity, but can
        never leave twice. Survivors cannot dispatch before this review. This
        is an imputation, not a recovered dispatch ledger.
        """
        req = self.req
        census = self.runner.tape.census
        ready = {
            b.stay_id: census.ready_minutes(req, b, ())
            for b in req.departure_bookings
            if b.shared_slots()
        }
        for k in live:
            if k in ready:
                ready[k] = np.maximum(ready[k], t * 30.0)
        allocation = allocate(req, ready, priority, census.dynamics)
        result = {}
        for b in req.departure_bookings:
            k = b.stay_id
            if k not in live:
                continue
            if b.shared_slots():
                result[k] = allocation.exits[k]
            else:
                # Exponential handoff has the memoryless residual law.
                result[k] = np.maximum(t * 30.0, opening_minutes(req, b, ())) + census.handoffs[k]
        return result

    def restart(
        self, plans: list[Plan], prefix: Array, tape: ScenarioTape
    ) -> tuple[Array, Array, Callable[[int, Array], Array]]:
        req = self.req
        if not plans or tape is not self.runner.tape:
            raise ValueError("Require the replay tape and at least one plan")
        t = len(prefix)
        if t:
            if any(
                p.priority != plans[0].priority or p.cleaning != plans[0].cleaning for p in plans
            ):
                raise ValueError("Past dispatch and cleaning must remain unchanged")
            remaining, cohorts = self._survivors(prefix)
            booked = self._calendar(
                t, plans[0].priority, frozenset(remaining.intersection(self.floor))
            )
            exits = self._ordinary(t)
            old = np.zeros((req.steps, req.samples, 3))
            for k in remaining:
                minutes = booked[k] if k in booked else exits[k]
                h = (minutes // 30).astype(np.int64)
                valid = np.flatnonzero(h < req.steps)
                old[h[valid], valid, self.stays[k]] += 1
            by_plan = np.broadcast_to(old[:, :, None, :], (*old.shape[:2], len(plans), 3))
        else:
            if isinstance(self.runner, _Conditional):
                raise ValueError("Origin forecasts require the initial allocation calendar")
            allocations = self.runner.allocations
            cohorts = np.zeros((0, 3))
            counts = {
                k: tape.census.by_unit(req, (), allocations[k]) for k in {p.priority for p in plans}
            }
            by_plan = np.stack([counts[p.priority] for p in plans], axis=2)
        return by_plan, cohorts, self._cleaner(plans, prefix)
