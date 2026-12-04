"""One departure law and one paired draw per stay from the last observed census."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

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


def remaining_quantile(age: float, scale: float, shape: float, p: Array | float) -> Array:
    # Invert S(age+t)/S(age); use log1p and expm1 to preserve precision for long stays.
    e = -np.log1p(-np.asarray(p))
    if age == 0:
        return np.asarray(scale * e ** (1 / shape))
    return np.asarray(age * np.expm1(np.log1p(e / (age / scale) ** shape) / shape))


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


@dataclass(frozen=True)
class CensusDraws:
    # Fixed exits are aggregated once. Dedicated slots can move, but the sampled
    # handoff is paired across plans, including the delayed-transport sensitivity.
    grid: Array
    fixed_counts: Array
    fixed_steps: dict[str, Steps]
    handoffs: dict[str, Array]

    def booked_steps(
        self, req: ScenarioRequest, booking: DepartureBooking, accepted: tuple[str, ...]
    ) -> Steps:
        minutes = opening_minutes(req, booking, accepted) + self.handoffs[booking.stay_id]
        return np.searchsorted(self.grid, minutes, side="right")

    def by_unit(self, req: ScenarioRequest, accepted: tuple[str, ...]) -> Array:
        if not req.departure_bookings:
            return self.fixed_counts
        counts = self.fixed_counts.copy()
        units = {w.id: i for i, w in enumerate(req.origin.wards)}
        stay_units = {s.id: units[s.unit_id] for s in req.stays}
        for booking in req.departure_bookings:
            add_exits(
                counts, self.booked_steps(req, booking, accepted), stay_units[booking.stay_id]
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
    return CensusDraws(grid, counts, fixed, handoffs)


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
    stays: tuple[Stay, ...] | None = None,
) -> list[dict[str, Any]]:
    """Analytic forecasts conditional on presence at decision, plus matched draw counts."""
    result = []
    bookings = {b.stay_id: b for b in req.departure_bookings}
    for s in req.stays if stays is None else stays:
        booking = bookings.get(s.id)
        age = (req.origin.at - s.admitted_at).total_seconds() / 3600
        if booking is None:
            scale, k = stay_parameters(s, coef)
            measured_age = (req.origin.observed_at - s.admitted_at).total_seconds() / 3600
            present = np.exp(-((age / scale) ** k - (measured_age / scale) ** k))
            q = remaining_quantile(age, scale, k, QUANTILES)
            margin = (margins or {}).get("admission" if age == 0 else "current", 0.0)
            interval = [max(0.0, float(q[0] - margin)), float(q[2] + margin)]
            hazards = ((age + np.array([req.horizon_hours, 24])) / scale) ** k - (age / scale) ** k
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
            "departure_basis": "dedicated_slots_and_handoff" if booking else "fitted_stay",
        }
        if draws is not None:
            steps = (
                draws.booked_steps(req, booking, accepted) if booking else draws.fixed_steps[s.id]
            )
            row.update(sampled_exits(steps, len(draws.grid) - req.steps, req.steps))
        result.append(row)
    return result
