"""Hourly structural digital twin of a group of units, with paired counterfactual branches.

Structural causal model (per hour t):
- exogenous U: the episode (arrivals with their clinical duration, destination, downstream
  delay under usual practice, and three uniform draws per patient: uncertain action effect,
  accuracy of the predicted orientation, usual-practice hosting delay), plus capacity per
  unit and hour;
- endogenous V: queue, census, hosting unit, exits, outliers, cancellations;
- usual practice is built in: FIFO placement in the requested unit, hosting in the unit with
  most free beds once the patient has waited his own hosting delay (drawn at his `u_host`
  from the training distribution of observed hosting waits, `outlier_after_h` without one),
  elective admissions cancelled when no bed is free, downstream request sent at the medical
  discharge decision.

All randomness is in U, fixed before the run, so a cloned state followed by another action
is an exact twin counterfactual (common random numbers). Action effect sizes are explicit
hypotheses in `TwinConfig`, not quantities identified from the stay data.

Early downstream request (`demander_aval`, bench v2): the true downstream need (destination
smr, ehpad, had or autre_etab) is hidden; the team sees a predicted orientation, right when
the patient's `u_signal` < `orientation_accuracy`. A request at hour t_r for a patient
cleared later at hour d, whose observed downstream delay counted from d is D, brings the
offer to t_r + D. If the offer comes after d, the remaining downstream wait becomes
t_r + D - d (d - t_r hours gained); otherwise the offer is lost (a new request leaves at d,
no gain) unless `offer_held`, in which case the patient leaves at d. Without a true need
the request has no effect. Every request costs `w_request`.

Observability: remaining clinical duration, remaining downstream delay, true downstream
need and every exogenous uniform are terms the hospital does not know. Policies, masks and
action targeting only use what is observable at decision time: census, queue and waits,
admission hour, the hour of the medical discharge decision once it has been taken, the
predicted orientation, the request status and aggregates of past data.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .calibrate import QUANTILES
from .contract import DESTINATIONS, PROVENANCES

# appended types keep the ids of the earlier ones (action = 1 + type * units + unit)
ACTION_TYPES = ("accelerer_aval", "ouvrir_lit", "heberger", "demander_aval")
PROGRAMME = PROVENANCES.index("programme")
AVAL_DESTINATIONS = frozenset(
    DESTINATIONS.index(name) for name in ("smr", "ehpad", "had", "autre_etab")
)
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
    "requests",
    "requests_effective",  # requests that shortened the downstream wait (at clearance)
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
    request_budget_per_day: int = 4
    orientation_accuracy: float = 0.8
    offer_held: bool = False
    w_request: float = 0.5
    # usual-practice hosting delay grid at the levels `calibrate.QUANTILES` (training data);
    # empty: every patient is hosted after `outlier_after_h` hours
    hosting_delay_quantiles: tuple[float, ...] = ()


def sample_effects(rng: np.random.Generator, base: TwinConfig) -> TwinConfig:
    """One draw of the declared prior on the action effects the data do not identify
    (preregistered bench v2, item 4); every other field comes from `base`."""
    return replace(
        base,
        expedite_success=float(rng.uniform(0.3, 0.9)),
        expedite_hours=int(rng.integers(12, 37)),
        outlier_los_factor=float(rng.uniform(1.05, 1.4)),
        orientation_accuracy=float(rng.uniform(0.6, 0.95)),
        offer_held=bool(rng.random() < 0.3),
    )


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
        "need_aval",
        "u_signal",
        "oriented_aval",
        "requested_h",
        "u_host",
        "host_after",
    )

    def __init__(
        self,
        pid: int,
        unit_req: int,
        clinical_left: int,
        aval_left: int,
        u_effect: float,
        *,
        need_aval: bool,
        u_signal: float,
        oriented_aval: bool,
        u_host: float,
        host_after: int,
    ) -> None:
        self.pid = pid
        self.unit_req = unit_req
        self.host = -1
        self.clinical_left = clinical_left  # hidden
        self.aval_left = aval_left  # hidden
        self.waited = 0
        self.outlier = False
        self.expedited = False
        self.u_effect = u_effect  # hidden
        self.admitted_h = 0
        self.cleared_h: int | None = None  # hour of the medical discharge decision (observable)
        self.need_aval = need_aval  # hidden: true downstream need
        self.u_signal = u_signal  # hidden
        self.oriented_aval = oriented_aval  # observable: predicted orientation
        self.requested_h: int | None = None  # observable: hour of an early downstream request
        self.u_host = u_host  # hidden
        self.host_after = host_after  # hidden: usual-practice hosting delay of this patient

    def copy(self) -> Patient:
        other = Patient(
            self.pid,
            self.unit_req,
            self.clinical_left,
            self.aval_left,
            self.u_effect,
            need_aval=self.need_aval,
            u_signal=self.u_signal,
            oriented_aval=self.oriented_aval,
            u_host=self.u_host,
            host_after=self.host_after,
        )
        other.host, other.waited = self.host, self.waited
        other.outlier, other.expedited = self.outlier, self.expedited
        other.admitted_h, other.cleared_h = self.admitted_h, self.cleared_h
        other.requested_h = self.requested_h
        return other


@dataclass
class TwinState:
    t: int
    units: list[list[Patient]]
    queue: list[Patient]
    surge: list[tuple[int, int]]  # (unit, until hour exclusive)
    budget: int  # expedites left today
    request_budget: int = 0  # downstream requests left today
    totals: dict[str, float] = field(default_factory=lambda: dict.fromkeys(TOTALS, 0.0))

    def clone(self) -> TwinState:
        return TwinState(
            t=self.t,
            units=[[p.copy() for p in unit] for unit in self.units],
            queue=[p.copy() for p in self.queue],
            surge=list(self.surge),
            budget=self.budget,
            request_budget=self.request_budget,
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
        grid = self.config.hosting_delay_quantiles
        self._host_grid = np.asarray(grid, dtype=np.float64)
        self._host_levels = np.linspace(QUANTILES[0], QUANTILES[-1], len(grid))

    # -- patients ------------------------------------------------------------------------
    def hosting_delay(self, u_host: float) -> int:
        """Usual-practice hosting delay of a patient, drawn at his exogenous uniform from the
        (trimmed) training distribution of observed hosting waits."""
        if not len(self._host_grid):
            return self.config.outlier_after_h
        level = QUANTILES[0] + u_host * (QUANTILES[-1] - QUANTILES[0])
        return max(0, round(float(np.interp(level, self._host_levels, self._host_grid))))

    def _patient(
        self,
        pid: int,
        unit_req: int,
        clinical_left: int,
        aval_left: int,
        destination: int,
        u_effect: float,
        u_signal: float,
        u_host: float,
    ) -> Patient:
        need = destination in AVAL_DESTINATIONS
        oriented = need if u_signal < self.config.orientation_accuracy else not need
        return Patient(
            pid,
            unit_req,
            clinical_left,
            aval_left,
            u_effect,
            need_aval=need,
            u_signal=u_signal,
            oriented_aval=oriented,
            u_host=u_host,
            host_after=self.hosting_delay(u_host),
        )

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

    def request_eligible(self, state: TwinState, unit: int) -> list[Patient]:
        """Patients in `unit` a downstream request may target: physically present, not yet
        medically cleared, not yet requested, predicted orientation "downstream"."""
        return [
            p
            for p in state.units[unit]
            if p.cleared_h is None and p.requested_h is None and p.oriented_aval
        ]

    def request_candidate(self, state: TwinState, unit: int) -> Patient | None:
        """Eligible patient with the longest elapsed stay (t - admission hour), then pid."""
        ranked = [(p.admitted_h, p.pid, p) for p in self.request_eligible(state, unit)]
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
            if state.request_budget > 0 and self.request_candidate(state, u) is not None:
                allowed[self.encode("demander_aval", u)] = True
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
        if kind == "demander_aval":
            patient = self.request_candidate(state, unit)
            assert patient is not None
            patient.requested_h = state.t  # the effect, if any, is known at clearance
            state.request_budget -= 1
            state.totals["requests"] += 1
            return cfg.w_request
        if kind == "ouvrir_lit":
            state.surge.append((unit, state.t + cfg.surge_duration_h))
            return 0.0
        patient = self._hosting_candidate(state, unit)
        assert patient is not None
        state.queue.remove(patient)
        self._admit(state, patient, unit, outlier=True)
        state.totals["outliers"] += 1
        return cfg.w_outlier

    def _clear(self, state: TwinState, patient: Patient, t: int) -> None:
        """Medical discharge decision at hour d = t. Usual practice sends the downstream
        request now: the offer comes D = aval_left hours later. An earlier request at t_r on a
        true need brought the offer to t_r + D."""
        patient.cleared_h = t
        if patient.requested_h is None or not patient.need_aval:
            return
        before = patient.aval_left
        offer = patient.requested_h + before
        if offer > t:
            patient.aval_left = offer - t  # gain t - t_r hours
        elif self.config.offer_held:
            patient.aval_left = 0  # offer kept until the decision: leaves at once
        # else: offer lost before the decision, a new request leaves now, no gain
        if patient.aval_left < before:
            state.totals["requests_effective"] += 1

    # -- dynamics ------------------------------------------------------------------------
    def _refill(self, state: TwinState) -> None:
        """Daily budgets, available from the first hour of each day."""
        if state.t % 24 == 0:
            state.budget = self.config.expedite_budget_per_day
            state.request_budget = self.config.request_budget_per_day

    def initial_state(self) -> TwinState:
        """Observed state at the episode start (empty only for aggregate-only episodes)."""
        state = TwinState(t=0, units=[[] for _ in range(self.U)], queue=[], surge=[], budget=0)
        self._refill(state)
        for init in self.episode.initial:
            p = self._patient(
                init.pid,
                init.unit_req,
                init.clinical_left,
                init.aval_left,
                init.destination,
                init.u_effect,
                init.u_signal,
                init.u_host,
            )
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
        cost = self._apply(state, action)
        state.surge = [(u, until) for u, until in state.surge if until > t]
        for u in range(self.U):
            kept = []
            for p in state.units[u]:
                if p.clinical_left > 0:
                    p.clinical_left -= 1
                    if p.clinical_left == 0:
                        self._clear(state, p, t)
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
            patient = self._patient(
                arrival.pid,
                arrival.unit,
                arrival.clinical_h,
                arrival.aval_h,
                arrival.destination,
                arrival.u_effect,
                arrival.u_signal,
                arrival.u_host,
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
            if p.waited >= p.host_after:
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
        self._refill(state)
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
