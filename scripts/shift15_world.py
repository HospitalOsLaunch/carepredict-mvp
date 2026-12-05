"""Evaluator-only physical worlds for fixed and revised shift plans.

One H8 path carries the original patients, cleaning queue, transport calendar,
dated loans and admitted cohorts throughout. Alternatives share random tapes.
The hidden pressure coefficient changes only admissions, never the request.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache

import numpy as np
from scipy.special import expit, ndtr  # type: ignore[import-untyped]
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world.scenario_contract import CleaningPriority, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, arrivals_design, available_staff, initial_state
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import SHAPE, make_requests, quantile
from scripts.latent_regime_data import incoming
from scripts.latent_resource_training_data import Plan, calendar
from scripts.selection_data import build

SITES = range(15100, 15124)
SMOKE = 15099
AT = datetime(2027, 1, 4, 10, tzinfo=UTC)
EPISODE = 0


@lru_cache(maxsize=25)
def _base(site: int) -> ScenarioRequest:
    if site != SMOKE and site not in SITES:
        raise ValueError("Unknown development site")
    # Eligibility depends only on the observed census and declared action feasibility.
    for base in make_requests(site, 12, 1504, nodes=3):
        if len({s.unit_id for s in base.stays}) != 3:
            continue
        req = build(site, EPISODE, redate(base.model_dump(), AT - base.origin.at), None)
        if any(p.moves for p in req.plans):
            return req
    raise ValueError(f"No eligible census for site {site}")


def request(site: int, samples: int = 32) -> ScenarioRequest:
    """Same observable origin for every regime and evaluator draw."""
    if type(site) is not int or type(samples) is not int:
        raise ValueError("Require integer site and sample count")
    raw = _base(site).model_dump()
    raw["samples"] = samples
    return ScenarioRequest.model_validate(raw)


def amplitude(site: int) -> float:
    return float(np.random.default_rng([site, 1501]).uniform(0.75, 1.55))


class _Cleaning:
    """Share one physical queue while cleaning priority and exit history agree.

    On the first divergence, copy the queue, servers and per-unit RNG states
    before dispatch. This avoids independently replaying hundreds of identical
    cleaning histories along the delayed staffing branches.
    """

    def __init__(self, req: ScenarioRequest, menu: list[Plan], seed: int):
        self.queues: list[CleaningMeter] = []
        index: dict[CleaningPriority | None, int] = {}
        parents = []
        for p in menu:
            key = p.cleaning
            if key not in index:
                index[key] = len(index)
                self.queues.append(CleaningMeter(req, key, seed))
            parents.append(index[key])
        self.parents = np.array(parents)

    def advance(self, h: int, exits: Array) -> Array:
        keys = np.column_stack((self.parents, exits))
        branches, inverse = np.unique(keys, axis=0, return_inverse=True)
        queues = []
        blocked = []
        for j, row in enumerate(branches):
            queue = self.queues[int(row[0])]
            if j + 1 < len(branches) and branches[j + 1, 0] == row[0]:
                queue = deepcopy(queue)
            queues.append(queue)
            blocked.append(queue(h, row[1:]))
        self.queues = queues
        self.parents = inverse.reshape(-1)
        return np.asarray(blocked)[self.parents]


def truth(req: ScenarioRequest, site: int, plans: list[Plan], draw: int) -> Array:
    """Return [positive/zero/negative, plan, tick, ward, channel].

    Vectorized extension of shift14_data.batched. Use a single draw across
    plans and regimes, independent of the forecast seed and sample count.
    No decisions are made here. The caller can reveal completed intervals
    only, switching to branches with exactly identical realized prefixes.
    """
    if type(site) is not int or req != _base(site).model_copy(update={"samples": req.samples}):
        raise ValueError("Wrong development origin")
    return paired_paths(req, site, plans, draw, amplitude(site), 15_000_000_000)


def paired_paths(
    req: ScenarioRequest, site: int, plans: list[Plan], draw: int, a: float, seed_base: int
) -> Array:
    """Shared physical meter. Each experiment validates its origin and fixes its seed family."""
    if type(draw) is not int or not 0 <= draw < 1_000_000 or not plans:
        raise ValueError("Require a nonempty menu and integer draw in [0, 1000000)")
    schedules = {}
    for p in plans:
        if p.moves not in schedules:
            req.check_plan(p.moves)
            schedules[p.moves] = available_staff(req, p.moves)
        if not req.shared_resources or (
            p.priority is not None and p.priority not in req.shared_resources.compare_priorities
        ):
            raise ValueError("Unknown transport priority")
        if p.cleaning and all(c.cleaning_priority != p.cleaning for c in req.plans):
            raise ValueError("Unknown cleaning priority")
    menu = plans * 3
    gains = np.repeat([a, 0.0, -a], len(plans))[:, None]
    clock = calendar(req, site, EPISODE, draw)
    departures = {u: clock.dispatch(u)[0] for u in {p.priority for p in plans}}
    seed = seed_base + site * 1_000_000 + draw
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
    old_by_priority = {k: np.zeros((steps, u)) for k in departures}
    for stay in req.stays:
        stay_age = (req.origin.at - stay.admitted_at).total_seconds() / 3600
        t = float(
            quantile(stay.planned, stay.complex_discharge_at_admission, stay_age, rng.random(1))[0]
        )
        for priority, times in departures.items():
            hour = times.get(stay.id, t)
            if hour < req.horizon_hours:
                old_by_priority[priority][int(hour * 2), units[stay.unit_id]] += 1
    old = np.stack([old_by_priority[p.priority] for p in menu], axis=1)
    ua = rng.uniform(1e-9, 1 - 1e-9, (steps, u))
    ue = rng.uniform(1e-9, 1 - 1e-9, (steps, steps, u))
    noise = rng.normal(0, 3, (steps, u))
    cdf = np.r_[0.0, ndtr(np.log(np.arange(1, steps) * 0.5 / 24) / SHAPE)]
    hazard = np.diff(cdf) / (1 - cdf[:-1])
    staffing = np.stack([schedules[p.moves] for p in menu], axis=1)
    cleaning = _Cleaning(req, menu, seed)
    q, occ, work = initial_state(req).T
    cohorts = np.empty((steps, len(menu), u))
    offsets = np.zeros((len(menu), u))
    rows = []
    for h in range(steps):
        staff = staffing[h]
        exits = old[h].copy()
        if h:
            # Empty cohorts produce no exits. Skip their inverse CDF evaluations.
            age, branch, ward = np.nonzero(cohorts[:h])
            left = np.zeros_like(cohorts[:h])
            left[age, branch, ward] = binom.ppf(
                ue[h, age, ward], cohorts[age, branch, ward], hazard[h - 1 - age]
            )
            exits += left.sum(axis=0)
            cohorts[:h] -= left
        blocked = cleaning.advance(h, exits)
        possible = np.minimum(q + arrivals[h], beds - occ + exits - blocked)
        logit = -1.3 + 1.7 * (staff * 4 / beds) - 0.75 * np.tanh(work / (10 * beds))
        logit += gains * offsets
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
    paths = np.stack(rows)
    check_conservation(req, paths)
    return paths.swapaxes(0, 1).reshape(3, len(plans), steps, u, 8)
