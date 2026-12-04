"""One departure law and one paired draw per stay from the last observed census."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .residual_delays import DelayModel, PendingLaw, learn
from .residual_delays import remaining_quantile as remaining_quantile
from .resource_dynamics import Dynamics, learn_resources
from .resource_queue import Allocation, allocate
from .scenario_contract import DepartureBooking, ScenarioRequest, Stay

Array = NDArray[np.float64]
Steps = NDArray[np.intp]
QUANTILES = np.array([0.1, 0.5, 0.9])


def stay_parameters(s: Stay | None, coeff: Array) -> tuple[float, float]:
    x = np.array(
        [
            1.0,
            float(s.planned if s else False),
            float(s.complex_discharge_at_admission if s else False),
        ]
    )
    return float(np.exp(x @ coeff[:3])), float(np.exp(coeff[3]))


def opening_minutes(
    req: ScenarioRequest, booking: DepartureBooking, accepted: tuple[str, ...]
) -> float:
    """The last observation establishes presence, even if both slots were already open."""
    return max(0.0, (booking.opens_at(accepted) - req.origin.observed_at).total_seconds() / 60)


def handoff_minutes(booking: DepartureBooking, p: Array) -> Array:
    return np.asarray(-np.log1p(-p) * booking.handoff_median_minutes / np.log(2))


def add_exits(counts: Array, steps: Steps, unit: int) -> None:
    valid = np.flatnonzero(steps < len(counts))
    np.add.at(counts, (steps[valid], valid, np.full(valid.size, unit)), 1)


def pending_legs(
    model: DelayModel | None, booking: DepartureBooking, accepted: tuple[str, ...]
) -> list[PendingLaw]:
    if model is None:
        return []
    replaced = {o.resource for o in booking.offers if o.id in accepted}
    return [
        model.pending[(booking.stay_id, kind)]
        for kind in ("transport", "smr")
        if kind not in replaced and (booking.stay_id, kind) in model.pending
    ]


def pending_forecast(
    req: ScenarioRequest,
    booking: DepartureBooking,
    accepted: tuple[str, ...],
    legs: list[PendingLaw],
) -> tuple[float, Array, Array]:
    """Exact mixture for the same discretized availability laws as the physical draws."""
    floor = opening_minutes(req, booking, accepted)
    # CDF of the maximum of independent availabilities, including the binding slot floor.
    times = np.unique(np.maximum(floor, np.concatenate([leg.support for leg in legs])))
    cdf = np.ones_like(times)
    for leg in legs:
        cdf *= np.searchsorted(leg.support, times, side="right") / len(leg.support)
    mass = np.diff(cdf, prepend=0.0)
    times, mass = times[mass > 0], mass[mass > 0]
    lag = req.origin.lag_minutes
    rate = np.log(2) / booking.handoff_median_minutes
    # Condition on presence at decision, including paths already in final handoff.
    # Eligible replacements precede their original floor but follow the decision,
    # so switching plans cannot alter presence during the observation gap.
    log_mass = np.log(mass) - rate * np.maximum(lag - times, 0.0)
    log_present = 0.0 if times[0] >= lag else np.logaddexp.reduce(log_mass)
    weights = np.exp(log_mass - log_present)
    wait = np.maximum(times - lag, 0.0)

    def exit_cdf(minutes: float) -> float:
        return float(weights @ -np.expm1(-rate * np.maximum(minutes - wait, 0.0)))

    def quantile(p: float) -> float:
        lo, hi = 0.0, float(wait[-1] - np.log1p(-p) / rate)
        for _ in range(60):
            mid = (lo + hi) / 2
            if exit_cdf(mid) < p:
                lo = mid
            else:
                hi = mid
        return hi / 60

    q = np.array([quantile(float(p)) for p in QUANTILES])
    probabilities = np.clip([exit_cdf(req.horizon_hours * 60), exit_cdf(1440)], 0, 1)
    return min(1.0, float(np.exp(log_present))), q, probabilities


@dataclass(frozen=True)
class CensusDraws:
    # Fixed exits are aggregated once. Dedicated slots can move, but the sampled
    # handoff is paired across plans, including the delayed-transport sensitivity.
    grid: Array
    fixed_counts: Array
    fixed_steps: dict[str, Steps]
    handoffs: dict[str, Array]
    delays: DelayModel | None = None
    dynamics: Dynamics | None = None

    def ready_minutes(
        self, req: ScenarioRequest, booking: DepartureBooking, accepted: tuple[str, ...]
    ) -> Array:
        opening = np.full(req.samples, opening_minutes(req, booking, accepted))
        for leg in pending_legs(self.delays, booking, accepted):
            np.maximum(opening, leg.draws, out=opening)
        return opening + self.handoffs[booking.stay_id]

    def dispatch(
        self, req: ScenarioRequest, accepted: tuple[str, ...], priority: str | None = None
    ) -> Allocation | None:
        if not req.shared_resources:
            return None
        ready = {
            b.stay_id: self.ready_minutes(req, b, accepted)
            for b in req.departure_bookings
            if b.shared_slots()
        }
        return allocate(req, ready, priority, self.dynamics)

    def booked_steps(
        self,
        req: ScenarioRequest,
        booking: DepartureBooking,
        accepted: tuple[str, ...],
        allocation: Allocation | None = None,
    ) -> Steps:
        if booking.shared_slots():
            allocation = allocation or self.dispatch(req, accepted)
            assert allocation is not None
            minutes = allocation.exits[booking.stay_id]
        else:
            minutes = self.ready_minutes(req, booking, accepted)
        return np.searchsorted(self.grid, minutes, side="right")

    def by_unit(
        self, req: ScenarioRequest, accepted: tuple[str, ...], allocation: Allocation | None = None
    ) -> Array:
        if not req.departure_bookings:
            return self.fixed_counts
        allocation = allocation or self.dispatch(req, accepted)
        counts = self.fixed_counts.copy()
        units = {w.id: i for i, w in enumerate(req.origin.wards)}
        stay_units = {s.id: units[s.unit_id] for s in req.stays}
        for booking in req.departure_bookings:
            add_exits(
                counts,
                self.booked_steps(req, booking, accepted, allocation),
                stay_units[booking.stay_id],
            )
        return counts


def draw_census(
    req: ScenarioRequest, coeff: Array, grid: Array, rng: np.random.Generator
) -> CensusDraws:
    units = {w.id: i for i, w in enumerate(req.origin.wards)}
    counts = np.zeros((len(grid), req.samples, len(units)))
    fixed: dict[str, Steps] = {}
    handoffs: dict[str, Array] = {}
    bookings = {b.stay_id: b for b in req.departure_bookings}
    for s in sorted(req.stays, key=lambda s: s.id):
        draw = rng.random(req.samples)
        if s.id in bookings:
            handoffs[s.id] = handoff_minutes(bookings[s.id], draw)
            continue
        age = (req.origin.observed_at - s.admitted_at).total_seconds() / 3600
        delay = remaining_quantile(age, *stay_parameters(s, coeff), draw)
        fixed[s.id] = np.searchsorted(grid, delay * 60, side="right")
        add_exits(counts, fixed[s.id], units[s.unit_id])
    return CensusDraws(grid, counts, fixed, handoffs, learn(req), learn_resources(req))


def sampled_exits(steps: Steps, bridge: int, horizon: int) -> dict[str, Any]:
    # Unconditional counts reconcile exactly with the physical paths. A departure
    # during the observation gap cannot be counted again after the decision.
    counts = np.bincount(steps, minlength=bridge + horizon + 1)
    return {
        "present_draws": int(counts[bridge:].sum()),
        "exit_draws_by_step": counts[bridge : bridge + horizon].tolist(),
        # -1 = left before decision, null = still present at horizon, else zero-based step.
        "example_exit_steps": [
            max(-1, int(h) - bridge) if h < bridge + horizon else None for h in steps[:3]
        ],
    }


def stay_forecasts(
    req: ScenarioRequest,
    coef: Array,
    margins: dict[str, float] | None = None,
    *,
    accepted: tuple[str, ...] = (),
    draws: CensusDraws | None = None,
    allocation: Allocation | None = None,
    stays: tuple[Stay, ...] | None = None,
) -> list[dict[str, Any]]:
    """Conditional forecasts with empirical quantiles for jointly dispatched stays."""
    result = []
    if req.shared_resources and draws is None:
        raise ValueError("Shared forecasts require paired census draws")
    if draws is not None and allocation is None:
        allocation = draws.dispatch(req, accepted)
    model = draws.delays if draws is not None else learn(req)
    bookings = {b.stay_id: b for b in req.departure_bookings}
    for s in req.stays if stays is None else stays:
        booking = bookings.get(s.id)
        age = (req.origin.at - s.admitted_at).total_seconds() / 3600
        legs = pending_legs(model, booking, accepted) if booking else []
        if booking is None:
            scale, k = stay_parameters(s, coef)
            measured_age = (req.origin.observed_at - s.admitted_at).total_seconds() / 3600
            present = np.exp(-((age / scale) ** k - (measured_age / scale) ** k))
            q = remaining_quantile(age, scale, k, QUANTILES)
            margin = (margins or {}).get("admission" if age == 0 else "current", 0.0)
            interval = [max(0.0, float(q[0] - margin)), float(q[2] + margin)]
            hazards = ((age + np.array([req.horizon_hours, 24])) / scale) ** k - (age / scale) ** k
            horizon_exit, exit_24 = -np.expm1(-hazards)
        elif booking.shared_slots():
            assert allocation is not None
            remaining = (allocation.exits[s.id] - req.origin.lag_minutes) / 60
            present = 1.0
            # Keep quantiles on feasible departures when the queue creates gaps.
            q = np.quantile(remaining, QUANTILES, method="inverted_cdf")
            interval = [float(q[0]), float(q[2])]
            horizon_exit = float((remaining < req.horizon_hours).mean())
            exit_24 = float((remaining < 24).mean())
        elif legs:
            present, q, probabilities = pending_forecast(req, booking, accepted, legs)
            interval = [float(q[0]), float(q[2])]
            horizon_exit, exit_24 = probabilities
        else:
            # Executable offers are accepted at or after the decision. They must
            # never change presence during the already elapsed observation gap.
            lag = req.origin.lag_minutes
            elapsed = max(0.0, lag - opening_minutes(req, booking, ()))
            rate = np.log(2) / booking.handoff_median_minutes
            present = np.exp(-elapsed * rate)
            wait = max(0.0, opening_minutes(req, booking, accepted) - lag)
            q = (wait + handoff_minutes(booking, QUANTILES)) / 60
            interval = [float(q[0]), float(q[2])]
            hazards = np.maximum(0.0, np.array([req.horizon_hours, 24]) * 60 - wait) * rate
            horizon_exit, exit_24 = -np.expm1(-hazards)
        row = {
            "probability_still_present": float(present),
            "remaining_interval80_hours": interval,
            "total_interval80_hours": [age + t for t in interval],
            "id": s.id,
            "unit_id": s.unit_id,
            "elapsed_hours": age,
            "remaining_p10_p50_p90_hours": q.tolist(),
            "total_p10_p50_p90_hours": (q + age).tolist(),
            "exit_within_horizon": float(horizon_exit),
            "exit_within_24h": float(exit_24),
            "departure_basis": "shared_dispatch_draws"
            if booking and booking.shared_slots()
            else "learned_availability_and_handoff"
            if legs
            else "dedicated_slots_and_handoff"
            if booking
            else "fitted_stay",
        }
        if draws is not None:
            steps = (
                draws.booked_steps(req, booking, accepted, allocation)
                if booking
                else draws.fixed_steps[s.id]
            )
            row.update(sampled_exits(steps, len(draws.grid) - req.steps, req.steps))
        result.append(row)
    return result
