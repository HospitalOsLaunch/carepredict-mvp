"""Paired synthetic shifts for the change and combination experiment.

The evaluation splits the physical reversal and loss of detailed observations
into separate interventions. A site keeps its exogenous streams across all four
conditions. The public census feed stays current even during a label outage.
Each decision rebuilds individual cases and resource details using the same
site and tick seeds, conditional on the observed aggregate census. This is a
conditional decision benchmark, without individual longitudinal continuity.

The combined-plan meter is an extension of selection_data.batched. Keep the
previous experiment's sources byte-identical for archived selector replay.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

import numpy as np
from scipy.special import expit, ndtr  # type: ignore[import-untyped]
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world.contract import Frame, Reading
from hospitalos.latent_world.scenario_contract import ScenarioRequest, Stay
from hospitalos.latent_world.scenarios import Array, arrivals_design, available_staff, initial_state
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import SHAPE, make_requests, meter, quantile
from scripts.latent_regime_data import PeerPressure, incoming
from scripts.latent_resource_training_data import Plan, calendar
from scripts.replay_intrashift import Interval, Observation
from scripts.selection_data import build

CAL = range(14100, 14124)
TEST = range(14200, 14224)
SITES = (*CAL, *TEST)
CONDITIONS = ("stable", "shift", "delay", "both")
WARM = 4
TICKS = (4, 9, 15)
DRAWS = 32
CHANGE = 4
RESUME = 12
HALF = timedelta(minutes=30)
DATES = {k: datetime(2026, 12, d, 8, tzinfo=UTC) for k, d in (("cal", 7), ("test", 21))}


def split(site: int) -> str:
    if type(site) is int:
        if site in CAL:
            return "cal"
        if site in TEST:
            return "test"
    raise ValueError("Unknown development site")


def available_at(site: int) -> datetime:
    """Conservative release after the final H8 control is complete."""
    return DATES[split(site)] + timedelta(hours=16)


def _condition(site: int, condition: str) -> str:
    group = split(site)
    if condition not in CONDITIONS or (group == "cal" and condition != "stable"):
        raise ValueError("Unexpected condition for this cohort")
    return condition


@lru_cache(maxsize=48)
def _amplitude(site: int) -> float:
    return float(np.random.default_rng([site, 1401]).uniform(0.75, 1.55))


def describe(site: int, condition: str) -> dict[str, Any]:
    """Evaluator-only parameters. They never enter the query or its evidence."""
    _condition(site, condition)
    shift = condition in ("shift", "both")
    delayed = condition in ("delay", "both")
    a = _amplitude(site)
    return {
        "condition": condition,
        "mechanism": "reversal" if shift else "stable",
        "start": CHANGE if shift else None,
        "before": a,
        "after": -a if shift else a,
        "outage_start": CHANGE if delayed else None,
        "resume": RESUME if delayed else None,
    }


def strength(site: int, k: int, condition: str) -> float:
    sign = -1 if _condition(site, condition) in ("shift", "both") and k >= CHANGE else 1
    return sign * _amplitude(site)


def receipt(site: int, day: int, index: int, condition: str) -> tuple[datetime, datetime] | None:
    """Only post-boundary labels suffer the extra outage or permanent loss."""
    delayed = _condition(site, condition) in ("delay", "both")
    if not -WARM <= day <= 0 or not 0 <= index < 16:
        raise ValueError("Unknown factual interval")
    start = DATES[split(site)] + timedelta(days=day)
    end = start + (index + 1) * HALF
    if day < 0:
        return end, end
    rng = np.random.default_rng([site, index, 1402])
    release = end + int(rng.choice([0, 0, 0, 1, 2])) * HALF
    recorded = release + int(rng.random() < 0.25) * HALF
    if delayed and index >= CHANGE:
        if rng.random() < 0.15:
            return None
        recorded = max(recorded, start + RESUME * HALF)
    return release, recorded


def delivered(
    site: int, day: int, at: datetime, condition: str, after: datetime | None = None
) -> Observation | None:
    """As-of receipt, optionally incremental. Late gaps keep their original times."""
    if at.tzinfo is None or (after is not None and (after.tzinfo is None or after > at)):
        raise ValueError("Invalid observation cutoff")
    path = observed(site, day, condition)
    rows = []
    for j in range(len(path)):
        dates = receipt(site, day, j, condition)
        if dates and dates[1] <= at and (after is None or dates[1] > after):
            rows.append(
                Interval(index=j, released=dates[0], recorded=dates[1], row=path[j].tolist())
            )
    if not rows:
        return None
    return Observation(executed="no_op", intervals=sorted(rows, key=lambda r: r.recorded))


@lru_cache(maxsize=2)
def templates(site: int) -> tuple[ScenarioRequest, ...]:
    split(site)
    # The shared priority menu requires a request in every participating ward.
    # Select on the initial observable census before generating any outcomes.
    eligible = tuple(
        r for r in make_requests(site, 42, 1404, nodes=3) if len({s.unit_id for s in r.stays}) == 3
    )
    if len(eligible) < WARM + 17:
        raise ValueError("Insufficient complete initial censuses")
    return eligible[: WARM + 17]


@lru_cache(maxsize=16)
def _origin(site: int, day: int) -> ScenarioRequest:
    if not -WARM <= day <= 0:
        raise ValueError("Unknown factual day")
    at = DATES[split(site)] + timedelta(days=day)
    base = templates(site)[WARM + day]
    raw = redate(base.model_dump(), at - base.origin.at)
    for stay in raw["stays"]:
        stay["id"] = f"D{WARM + day}-{stay['id']}"
    return build(site, WARM + day, raw, None)


def origin(site: int, day: int) -> ScenarioRequest:
    return _origin(site, day).model_copy(deep=True)


class Law:
    def __init__(
        self, site: int, k: int, req: ScenarioRequest, condition: str, offset: Array | None = None
    ):
        self.site = site
        self.k = k
        self.condition = condition
        self.pressure = PeerPressure(incoming(req))
        if offset is not None:
            self.pressure.offset = offset.copy()

    def __call__(
        self, beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array
    ) -> Array:
        gain = strength(self.site, self.k, self.condition)
        self.k += 1
        return np.asarray(gain * self.pressure(beds, staff, blocked, arrivals, exits))


@lru_cache(maxsize=64)
def _observed(site: int, day: int, condition: str) -> Array:
    req = _origin(site, day)
    i = WARM + day
    seed = site * 10000 + i * 100
    path, _ = meter(
        req,
        (),
        seed,
        CleaningMeter(req, None, seed),
        realized_hours=calendar(req, site, i, 0).dispatch(None)[0],
        admission_offset=Law(site, 48 * day, req, condition),
    )
    check_conservation(req, path)
    return path


def observed(site: int, day: int, condition: str) -> Array:
    shift = _condition(site, condition) in ("shift", "both")
    return _observed(site, day, "shift" if shift and day == 0 else "stable").copy()


@lru_cache(maxsize=16)
def _offset(site: int, tick: int, condition: str) -> Array:
    """Carry the lagged pressure of completed factual intervals into controls."""
    req = _origin(site, 0)
    pressure = PeerPressure(incoming(req))
    beds = np.array([w.beds for w in req.origin.wards], dtype=float)
    staff = available_staff(req, ())
    for j, row in enumerate(observed(site, 0, condition)[:tick]):
        pressure(beds, staff[j], row[:, 6], row[:, 3], row[:, 5])
    return pressure.offset.copy()


def probe(site: int, tick: int, prefix: Array) -> ScenarioRequest:
    """Synchronized aggregate census only. Never import the regime or future outcomes."""
    start = _origin(site, 0)
    if not 1 <= tick <= start.steps or prefix.shape != (tick, 3, 8):
        raise ValueError("Require exactly the observed prefix")
    check_conservation(start, prefix)
    if np.any(np.delete(prefix, 2, axis=-1) % 1):
        raise ValueError("Counts must be integral")
    at = start.origin.at + tick * HALF
    base = templates(site)[WARM + tick]
    raw = redate(base.model_dump(), at - base.origin.at)
    o = start.origin
    history = list(o.history)
    staff = available_staff(start, ())
    for k, row in enumerate(prefix):
        t = start.origin.at + (k + 1) * HALF
        readings = {
            w.id: Reading(
                waiting=row[j, 0],
                occupied=row[j, 1],
                nursing_backlog_minutes=row[j, 2],
                arrivals=row[j, 3],
                staffing_delta=staff[k, j] - w.nurses,
            )
            for j, w in enumerate(o.wards)
        }
        history.append(Frame(at=t, available_at=t, wards=readings))
    commitments = [
        m.model_copy(update={"reference_at": m.reference_at or o.at}) for m in o.commitments
    ]
    raw["origin"] = dict(
        o.model_dump(),
        at=at,
        history=[v.model_dump() for v in history[-len(o.history) :]],
        commitments=commitments,
    )
    # Common seeded metadata per ward, independent of regimes and of the
    # number of occupied beds in preceding wards.
    stays = []
    for j, w in enumerate(o.wards):
        rng = np.random.default_rng([site, tick, j, 1405])
        for k in range(int(prefix[-1, j, 1])):
            stays.append(
                Stay(
                    id=f"P{tick}-{w.id}-{k}",
                    unit_id=w.id,
                    admitted_at=at - timedelta(hours=float(rng.uniform(0.1, 72))),
                    available_at=at,
                    planned=rng.random() < 0.45,
                    complex_discharge_at_admission=rng.random() < 0.28,
                )
            )
    raw["stays"] = stays
    return build(site, 32 + tick, raw, prefix[-1, :, 6])


def _check(
    req: ScenarioRequest, site: int, tick: int, number: int, condition: str, menu: Sequence[Plan]
) -> None:
    _condition(site, condition)
    if (
        req.origin.hospital_id != f"S{site}"
        or tick not in TICKS
        or req.origin.at != DATES[split(site)] + tick * HALF
    ):
        raise ValueError("Wrong decision origin")
    if type(number) is not int or not 1 <= number <= 99 or not menu:
        raise ValueError("Require a nonempty menu and control number from 1 to 99")


def draw(
    req: ScenarioRequest, site: int, tick: int, number: int, condition: str, menu: Sequence[Plan]
) -> Array:
    """Scalar reference using the original independent event meter."""
    _check(req, site, tick, number, condition, menu)
    i = 32 + tick
    seed = site * 10000 + i * 100 + number
    clock = calendar(req, site, i, number)
    offset = _offset(site, tick, condition)
    return np.stack(
        [
            meter(
                req,
                p.moves,
                seed,
                CleaningMeter(req, p.cleaning, seed),
                realized_hours=clock.dispatch(p.priority)[0],
                admission_offset=Law(site, tick, req, condition, offset),
            )[0]
            for p in menu
        ]
    )


def batched(
    req: ScenarioRequest, site: int, tick: int, number: int, condition: str, menu: Sequence[Plan]
) -> Array:
    """Vectorize the paired meter over plans, keeping one shared random tape."""
    _check(req, site, tick, number, condition, menu)
    i = 32 + tick
    clock = calendar(req, site, i, number)
    departures = {u: clock.dispatch(u)[0] for u in {p.priority for p in menu}}
    seed = site * 10000 + i * 100 + number
    rng = np.random.default_rng(seed)
    links = incoming(req)
    beds = np.array([w.beds for w in req.origin.wards])
    units = {w.id: j for j, w in enumerate(req.origin.wards)}
    steps, u = req.steps, len(beds)
    xf, rates = arrivals_design(req)
    weather = rng.normal(0, 0.25, (steps, 1))
    arrivals = rng.poisson(
        rates
        * np.exp(
            0.25 * xf[..., 1]
            + 0.35 * xf[..., 2]
            + 0.27 * (xf[..., 3] + weather)
            + 0.49 * xf[..., 4]
            + 0.09 * xf[..., 2] * xf[..., 4]
            + rng.normal(-0.025, 0.22, (steps, 1))
        )
    )
    old = np.zeros((steps, len(menu), u))
    for stay in req.stays:
        age = (req.origin.at - stay.admitted_at).total_seconds() / 3600
        t = float(
            quantile(stay.planned, stay.complex_discharge_at_admission, age, rng.random(1))[0]
        )
        for j, p in enumerate(menu):
            hour = departures[p.priority].get(stay.id, t)
            if hour < req.horizon_hours:
                old[int(hour * 2), j, units[stay.unit_id]] += 1
    ua = rng.uniform(1e-9, 1 - 1e-9, (steps, u))
    ue = rng.uniform(1e-9, 1 - 1e-9, (steps, steps, u))
    noise = rng.normal(0, 3, (steps, u))
    cdf = np.r_[0.0, ndtr(np.log(np.arange(1, steps) * 0.5 / 24) / SHAPE)]
    hazard = np.diff(cdf) / (1 - cdf[:-1])
    staffing = np.stack([available_staff(req, p.moves) for p in menu], axis=1)
    cleaning = [CleaningMeter(req, p.cleaning, seed) for p in menu]
    q, occ, work = initial_state(req).T
    cohorts = np.empty((steps, len(menu), u))
    offsets = np.broadcast_to(_offset(site, tick, condition), (len(menu), u)).copy()
    rows = []
    for h in range(steps):
        staff = staffing[h]
        exits = np.broadcast_to(old[h], cohorts.shape[1:]).copy()
        if h:
            left = binom.ppf(ue[h, :h, None, :], cohorts[:h], hazard[:h][::-1, None, None])
            exits += left.sum(axis=0)
            cohorts[:h] -= left
        blocked = np.stack(
            [c(h, e) for c, e in zip(cleaning, exits.reshape(-1, u), strict=True)]
        ).reshape(exits.shape)
        possible = np.minimum(q + arrivals[h], beds - occ + exits - blocked)
        logit = np.broadcast_to(
            -1.3 + 1.7 * (staff * 4 / beds) - 0.75 * np.tanh(work / (10 * beds)), exits.shape
        ).copy()
        logit += strength(site, tick + h, condition) * offsets
        pressure = np.tanh(
            2 * (1 - 4 * staff / beds) + 6 * blocked / beds + 3 * (arrivals[h] + exits) / beds - 0.5
        )
        offsets = 0.65 * offsets - 0.7 * (pressure @ links.T)
        admitted = binom.ppf(ua[h], possible, expit(logit))
        cohorts[h] = admitted
        occ = occ - exits + admitted
        q = q + arrivals[h] - admitted
        work = np.maximum(
            0, 0.72 * work + 1.95 * occ + 3.4 * q + 4.4 * admitted - 7.5 * staff + noise[h]
        )
        rows.append(
            np.stack(
                (
                    q,
                    occ,
                    work,
                    np.broadcast_to(arrivals[h], q.shape),
                    admitted,
                    exits,
                    blocked,
                    beds - occ - blocked,
                ),
                axis=-1,
            )
        )
    return np.stack(rows, axis=1)
