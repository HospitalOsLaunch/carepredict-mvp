"""Hourly structural digital twin of a group of units, with paired counterfactual branches.

Structural causal model (per hour t):
- exogenous U: the episode (arrivals with their clinical duration, destination, downstream
  delay under usual practice, and one uniform draw per patient for uncertain action effects),
  plus capacity per unit and hour;
- endogenous V: queue, census, hosting unit, exits, outliers, cancellations;
- usual practice is built in: FIFO placement in the requested unit, hosting in the unit with
  most free beds after `outlier_after_h` hours of wait, elective admissions cancelled when no
  bed is free.

All randomness is in U, fixed before the run, so a cloned state followed by another action
is an exact twin counterfactual (common random numbers). Action effect sizes are explicit
hypotheses in `TwinConfig`, not quantities identified from the stay data.

Observability: remaining clinical duration and remaining downstream delay are exogenous
terms the hospital does not know. Policies, masks and action targeting only use what is
observable at decision time: census, queue and waits, admission hour, and the hour of the
medical discharge decision once it has been taken.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .contract import PROVENANCES

ACTION_TYPES = ("accelerer_aval", "ouvrir_lit", "heberger")
PROGRAMME = PROVENANCES.index("programme")
TOTALS = (
    "arrivals",
    "admissions",
    "exits",
    "ed_wait_h",
    "outliers",
    "cancellations",
    "surge_bed_h",
    "aval_bed_h",
    "expedites",
    "reward",
)


@dataclass(frozen=True)
class TwinConfig:
    outlier_after_h: int = 4
    outlier_los_factor: float = 1.15
    expedite_hours: int = 24
    expedite_success: float = 0.6
    expedite_budget_per_day: int = 4
    surge_max: int = 2
    surge_duration_h: int = 24
    w_wait: float = 1.0
    w_outlier: float = 2.0
    w_cancel: float = 4.0
    w_surge_h: float = 0.4
    w_expedite: float = 0.5


class Patient:
    __slots__ = (
        "pid",
        "unit_req",
        "host",
        "clinical_left",
        "aval_left",
        "waited",
        "outlier",
        "expedited",
        "u_effect",
        "admitted_h",
        "cleared_h",
    )

    def __init__(
        self,
        pid: int,
        unit_req: int,
        clinical_left: int,
        aval_left: int,
        u_effect: float,
    ) -> None:
        self.pid = pid
        self.unit_req = unit_req
        self.host = -1
        self.clinical_left = clinical_left
        self.aval_left = aval_left
        self.waited = 0
        self.outlier = False
        self.expedited = False
        self.u_effect = u_effect
        self.admitted_h = 0
        self.cleared_h: int | None = None  # hour of the medical discharge decision (observable)

    def copy(self) -> Patient:
        other = Patient(self.pid, self.unit_req, self.clinical_left, self.aval_left, self.u_effect)
        other.host, other.waited = self.host, self.waited
        other.outlier, other.expedited = self.outlier, self.expedited
        other.admitted_h, other.cleared_h = self.admitted_h, self.cleared_h
        return other


@dataclass
class TwinState:
    t: int
    units: list[list[Patient]]
    queue: list[Patient]
    surge: list[tuple[int, int]]  # (unit, until hour exclusive)
    budget: int
    totals: dict[str, float] = field(default_factory=lambda: dict.fromkeys(TOTALS, 0.0))

    def clone(self) -> TwinState:
        return TwinState(
            t=self.t,
            units=[[p.copy() for p in unit] for unit in self.units],
            queue=[p.copy() for p in self.queue],
            surge=list(self.surge),
            budget=self.budget,
            totals=dict(self.totals),
        )

    def present(self) -> int:
        return sum(len(unit) for unit in self.units)


Policy = Callable[[TwinState], int]


def usual_practice(_: TwinState) -> int:
    return 0


class DigitalTwin:
    def __init__(self, episode: Episode, config: TwinConfig | None = None) -> None:
        self.episode = episode
        self.config = config or TwinConfig()
        self.U = episode.units
        self.n_actions = 1 + len(ACTION_TYPES) * self.U

    # -- actions -------------------------------------------------------------------------
    def decode(self, action: int) -> tuple[str, int] | None:
        if action == 0:
            return None
        kind, unit = divmod(action - 1, self.U)
        return ACTION_TYPES[kind], unit

    def encode(self, kind: str, unit: int) -> int:
        return 1 + ACTION_TYPES.index(kind) * self.U + unit

    def free_beds(self, state: TwinState, unit: int) -> int:
        t = min(state.t, self.episode.hours - 1)
        surge = sum(1 for u, _ in state.surge if u == unit)
        return int(self.episode.capacity[unit, t]) + surge - len(state.units[unit])

    def _expedite_candidate(self, state: TwinState, unit: int) -> Patient | None:
        """Medically cleared patient still present, not yet expedited, waiting longest since
        the discharge decision. Present and cleared implies a downstream wait is under way."""
        ranked = [
            (p.cleared_h, p.pid, p)
            for p in state.units[unit]
            if not p.expedited and p.cleared_h is not None
        ]
        return min(ranked, key=lambda item: (item[0], item[1]))[2] if ranked else None

    def _hosting_candidate(self, state: TwinState, unit: int) -> Patient | None:
        return next((p for p in state.queue if p.unit_req != unit), None)

    def mask(self, state: TwinState) -> NDArray[np.bool_]:
        allowed = np.zeros(self.n_actions, dtype=bool)
        allowed[0] = True
        for u in range(self.U):
            if state.budget > 0 and self._expedite_candidate(state, u) is not None:
                allowed[self.encode("accelerer_aval", u)] = True
            if len(state.surge) < self.config.surge_max:
                allowed[self.encode("ouvrir_lit", u)] = True
            if self.free_beds(state, u) > 0 and self._hosting_candidate(state, u) is not None:
                allowed[self.encode("heberger", u)] = True
        return allowed

    def _admit(self, state: TwinState, patient: Patient, unit: int, outlier: bool) -> None:
        if self.free_beds(state, unit) <= 0:
            raise RuntimeError("admission without a free bed")
        patient.host = unit
        patient.admitted_h = state.t
        if outlier:
            patient.outlier = True
            patient.clinical_left = math.ceil(
                patient.clinical_left * self.config.outlier_los_factor
            )
        state.units[unit].append(patient)
        state.totals["admissions"] += 1

    def _apply(self, state: TwinState, action: int) -> float:
        decoded = self.decode(action)
        if decoded is None:
            return 0.0
        if not self.mask(state)[action]:
            raise ValueError(f"infeasible action {decoded}")
        kind, unit = decoded
        cfg = self.config
        if kind == "accelerer_aval":
            patient = self._expedite_candidate(state, unit)
            assert patient is not None
            patient.expedited = True
            if patient.u_effect < cfg.expedite_success:
                patient.aval_left = max(0, patient.aval_left - cfg.expedite_hours)
            state.budget -= 1
            state.totals["expedites"] += 1
            return cfg.w_expedite
        if kind == "ouvrir_lit":
            state.surge.append((unit, state.t + cfg.surge_duration_h))
            return 0.0
        patient = self._hosting_candidate(state, unit)
        assert patient is not None
        state.queue.remove(patient)
        self._admit(state, patient, unit, outlier=True)
        state.totals["outliers"] += 1
        return cfg.w_outlier

    # -- dynamics ------------------------------------------------------------------------
    def initial_state(self) -> TwinState:
        """Observed state at the episode start (empty only for aggregate-only episodes)."""
        state = TwinState(t=0, units=[[] for _ in range(self.U)], queue=[], surge=[], budget=0)
        for init in self.episode.initial:
            p = Patient(init.pid, init.unit_req, init.clinical_left, init.aval_left, init.u_effect)
            p.waited, p.admitted_h, p.cleared_h = init.waited, init.admitted_h, init.cleared_h
            if init.host < 0:
                state.queue.append(p)
            else:
                p.host, p.outlier = init.host, init.host != init.unit_req
                state.units[init.host].append(p)
        state.totals["admissions"] = float(state.present())
        state.totals["arrivals"] = float(state.present() + len(state.queue))
        return state

    def done(self, state: TwinState) -> bool:
        return state.t >= self.episode.hours

    def step(self, state: TwinState, action: int) -> float:
        """Advance one hour in place; return the reward (negative disorganisation cost)."""
        if self.done(state):
            raise RuntimeError("episode finished")
        cfg, t = self.config, state.t
        if t % 24 == 0:
            state.budget = cfg.expedite_budget_per_day
        cost = self._apply(state, action)
        state.surge = [(u, until) for u, until in state.surge if until > t]
        for u in range(self.U):
            kept = []
            for p in state.units[u]:
                if p.clinical_left > 0:
                    p.clinical_left -= 1
                    if p.clinical_left == 0:
                        p.cleared_h = t
                elif p.aval_left > 0:
                    p.aval_left -= 1
                if p.clinical_left == 0 and p.aval_left == 0:
                    state.totals["exits"] += 1
                    continue
                if p.clinical_left == 0:
                    state.totals["aval_bed_h"] += 1
                kept.append(p)
            state.units[u] = kept
        cancellations = 0
        for arrival in self.episode.arrivals[t]:
            state.totals["arrivals"] += 1
            patient = Patient(
                arrival.pid, arrival.unit, arrival.clinical_h, arrival.aval_h, arrival.u_effect
            )
            if arrival.provenance == PROGRAMME:
                if self.free_beds(state, arrival.unit) > 0:
                    self._admit(state, patient, arrival.unit, outlier=False)
                else:
                    cancellations += 1
            else:
                state.queue.append(patient)
        outliers = 0
        waiting = []
        for p in state.queue:
            if self.free_beds(state, p.unit_req) > 0:
                self._admit(state, p, p.unit_req, outlier=False)
                continue
            if p.waited >= cfg.outlier_after_h:
                free = [(self.free_beds(state, u), -u) for u in range(self.U) if u != p.unit_req]
                best = max(free, default=(0, 0))
                if best[0] > 0:
                    self._admit(state, p, -best[1], outlier=True)
                    outliers += 1
                    continue
            p.waited += 1
            waiting.append(p)
        state.queue = waiting
        surge_open = len(state.surge)
        state.totals["ed_wait_h"] += len(waiting)
        state.totals["outliers"] += outliers
        state.totals["cancellations"] += cancellations
        state.totals["surge_bed_h"] += surge_open
        reward = -(
            cfg.w_wait * len(waiting)
            + cfg.w_outlier * outliers
            + cfg.w_cancel * cancellations
            + cfg.w_surge_h * surge_open
            + cost
        )
        state.totals["reward"] += reward
        state.t = t + 1
        return reward

    def check(self, state: TwinState) -> None:
        """Conservation of patients across queue, beds, exits and cancellations."""
        totals = state.totals
        if totals["admissions"] - totals["exits"] != state.present():
            raise RuntimeError("stock-flow conservation violated")
        accounted = state.present() + len(state.queue) + totals["exits"] + totals["cancellations"]
        if accounted != totals["arrivals"]:
            raise RuntimeError("arrival conservation violated")

    def reset(self, policy: Policy = usual_practice) -> TwinState:
        """Run the warm-up under `policy`, then zero the counters at the decision start."""
        state = self.initial_state()
        while state.t < self.episode.warmup_h:
            self.step(state, policy(state))
        self.check(state)
        state.totals = dict.fromkeys(TOTALS, 0.0)
        state.totals["admissions"] = float(state.present())  # carried-over census and queue
        state.totals["arrivals"] = float(state.present() + len(state.queue))
        return state

    def rollout(self, state: TwinState, policy: Policy, hours: int | None = None) -> float:
        """Run `policy` until the decision end, usual practice afterwards (tail)."""
        end = self.episode.hours if hours is None else min(self.episode.hours, state.t + hours)
        decision_end = self.episode.decision_end
        total = 0.0
        while state.t < end:
            total += self.step(state, policy(state) if state.t < decision_end else 0)
        return total


def counterfactual_returns(
    twin: DigitalTwin,
    state: TwinState,
    horizon_h: int,
    continuation: Policy = usual_practice,
) -> NDArray[np.float64]:
    """Return over `horizon_h` hours of each feasible action at `state` (NaN if infeasible).

    Every branch starts from the same cloned state and shares all exogenous draws: the
    differences between entries are twin counterfactual effects, without sampling noise.
    """
    mask = twin.mask(state)
    returns = np.full(twin.n_actions, np.nan)
    for action in np.flatnonzero(mask):
        branch = state.clone()
        total = twin.step(branch, int(action))
        total += twin.rollout(branch, continuation, horizon_h - 1)
        returns[action] = total
    return returns
