"""Three-ward chronological development panels for MAIN-H4-11.

Daily origins share a site layout but use independent censuses. A separate
factual tape supplies one completed maintenance path per day. The selected
regime is external to the generator and is absent from the forecast request.
"""

from __future__ import annotations

import argparse
import hashlib
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import expit, ndtr  # type: ignore[import-untyped]
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world.scenario_contract import Candidate, CleaningPriority, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, arrivals_design, available_staff, initial_state
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import SHAPE, make_requests, meter, quantile
from scripts.latent_resource_training_data import build_request, calendar, plans

SITES = range(11100, 11112)
WARM = 6
STEPS = 24
DRAWS = 32
WORLDS = ("control", "coupled")
START = datetime(2026, 11, 2, 8, tzinfo=UTC)


@lru_cache(maxsize=2)
def origins(site: int) -> tuple[ScenarioRequest, ...]:
    # Select on census only. At least one shared request must originate in
    # each of the three wards, before any future or regime is generated.
    return tuple(
        r for r in make_requests(site, 36, 1101, nodes=3) if len({s.unit_id for s in r.stays}) == 3
    )


@lru_cache(maxsize=48)
def _request(site: int, i: int) -> ScenarioRequest:
    if site not in SITES or not 0 <= i < WARM + STEPS:
        raise ValueError("Unknown regime experiment origin")
    base = origins(site)[i]
    at = START + timedelta(days=i)
    raw = redate(base.model_dump(), at - base.origin.at)
    raw["seed"] = site * 100 + i
    for stay in raw["stays"]:
        stay["id"] = f"D{i}-{stay['id']}"
    rng = np.random.default_rng([site, i, 1102])
    dirty = []
    durations = {}
    menu = []
    for ward in base.origin.wards:
        u = ward.id
        raw["thresholds"][u]["minimum_nurses"] = 2.0
        durations[u] = float(rng.integers(22, 59))
        vacant = ward.beds - int(base.origin.history[-1].wards[u].occupied)
        for j in range(rng.binomial(vacant, rng.uniform(0.25, 0.85))):
            dirty.append(
                {
                    "unit_id": u,
                    "bed_id": f"bed-{j}",
                    "dirty_since": at - timedelta(minutes=int(rng.integers(1, 90))),
                }
            )
        menu.append(
            Candidate(
                id=f"clean-{u}",
                cleaning_priority=CleaningPriority(unit_id=u, start_min=0, end_min=120),
            )
        )
    raw["bed_turnover"] = {
        "observed_at": at,
        "available_at": at,
        "teams": int(rng.integers(1, 3)),
        "service_minutes": durations,
        "jobs": dirty,
    }
    raw["plans"] = menu
    req = ScenarioRequest.model_validate(raw)
    move = base.plans[1].moves
    try:
        req.check_plan(move)
    except ValueError as exc:
        if "below its declared minimum" not in str(exc) and "exceed the donor" not in str(exc):
            raise
    else:
        menu.append(Candidate(id="nurse", moves=move))
    raw = build_request(site, i, req).model_dump()
    raw["plans"] = menu
    raw["samples"] = DRAWS
    raw["shared_resources"]["compare_priorities"] = [w.id for w in req.origin.wards]
    return ScenarioRequest.model_validate(raw)


def request(site: int, i: int) -> ScenarioRequest:
    return _request(site, i).model_copy(deep=True)


def incoming(req: ScenarioRequest) -> Array:
    """Normalized directed links from the observable layout, independently of learned weights."""
    units = {w.id: j for j, w in enumerate(req.origin.wards)}
    graph = np.zeros((len(units), len(units)))
    for edge in req.origin.edges:
        graph[units[edge.target], units[edge.source]] += edge.weight
    totals = graph.sum(axis=1, keepdims=True)
    if np.any(totals <= 0):
        raise ValueError("The experiment requires incoming neighbors for every ward")
    return np.asarray(graph / totals)


class PeerPressure:
    def __init__(self, links: Array):
        self.links = links
        self.offset = np.zeros(len(links))

    def __call__(
        self, beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array
    ) -> Array:
        # As in MAIN-H4-10, contemporaneous pressure can only affect later steps.
        current = self.offset
        pressure = np.tanh(
            2 * (1 - 4 * staff / beds) + 6 * blocked / beds + 3 * (arrivals + exits) / beds - 0.5
        )
        self.offset = 0.65 * current - 0.7 * (self.links @ pressure)
        return current


def draw(req: ScenarioRequest, site: int, i: int, number: int) -> Array:
    """Draw 0 is reserved for the observed no-op. Positive indices score all plans."""
    if not 0 <= number <= DRAWS:
        raise ValueError("Unexpected draw")
    menu = plans(req) if number else plans(req)[:1]
    clock = calendar(req, site, i, number)
    seed = site * 10000 + i * 100 + number
    links = incoming(req)
    out = np.empty((2, len(menu), 16, 3, 8))
    # Calendar draws are paired. Several plans differ only in cleaning or staffing.
    departures = {u: clock.dispatch(u)[0] for u in {p.priority for p in menu}}
    for j, p in enumerate(menu):
        for k, offset in enumerate((None, PeerPressure(links))):
            out[k, j], _ = meter(
                req,
                p.moves,
                seed,
                CleaningMeter(req, p.cleaning, seed),
                realized_hours=departures[p.priority],
                admission_offset=offset,
            )
    return out


def batched(req: ScenarioRequest, site: int, i: int, number: int) -> Array:
    """Same independent meter as draw(), vectorized over plans and worlds.

    Preserve the exact order of the scalar random tape. Regression tests
    compare every channel against draw(), including newly admitted cohorts.
    """
    if not 1 <= number <= DRAWS:
        raise ValueError("Scoring draws must be separate from the factual tape")
    menu = plans(req)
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
    cleaning = [CleaningMeter(req, p.cleaning, seed) for p in menu * 2]
    q, occ, work = initial_state(req).T
    cohorts = np.empty((steps, 2, len(menu), u))
    offsets = np.zeros((len(menu), u))
    rows = []
    for h in range(steps):
        staff = staffing[h]
        exits = np.broadcast_to(old[h], cohorts.shape[1:]).copy()
        if h:
            left = binom.ppf(
                ue[h, :h, None, None, :], cohorts[:h], hazard[:h][::-1, None, None, None]
            )
            exits += left.sum(axis=0)
            cohorts[:h] -= left
        blocked = np.stack(
            [c(h, e) for c, e in zip(cleaning, exits.reshape(-1, u), strict=True)]
        ).reshape(exits.shape)
        possible = np.minimum(q + arrivals[h], beds - occ + exits - blocked)
        logit = np.broadcast_to(
            -1.3 + 1.7 * (staff * 4 / beds) - 0.75 * np.tanh(work / (10 * beds)), exits.shape
        ).copy()
        logit[1] += offsets
        pressure = np.tanh(
            2 * (1 - 4 * staff / beds)
            + 6 * blocked[1] / beds
            + 3 * (arrivals[h] + exits[1]) / beds
            - 0.5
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
    return np.stack(rows, axis=2)


@lru_cache(maxsize=1)
def source_key() -> bytes:
    h = hashlib.sha256()
    for name in (
        Path(__file__).name,
        "latent_resource_training_data.py",
        "latent_bed_turnover_data.py",
        "latent_flow_benchmark.py",
        "latent_ward_stream.py",
    ):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.digest()


def key(req: ScenarioRequest) -> str:
    return hashlib.sha256(source_key() + req.model_dump_json().encode()).hexdigest()


def load(folder: Path, site: int, i: int, world: str, *, observed: bool) -> Array:
    if world not in WORLDS:
        raise ValueError("Unknown paired world")
    req = _request(site, i)
    name = world + ("_factual" if observed else "_truth")
    shape = (1, 1) if observed else (DRAWS if i >= WARM else 0, len(plans(req)))
    with np.load(folder / f"{site}-{i}.npz", allow_pickle=False) as data:
        result: Array = data[name]
        if (
            data["key"].item() != key(req)
            or result.shape != (*shape, 16, 3, 8)
            or not np.isfinite(result).all()
            or np.any(result < 0)
            or data[name + "_sha"].item() != hashlib.sha256(result.tobytes()).hexdigest()
        ):
            raise ValueError("Stale or invalid regime data")
        return result


def factual(folder: Path, site: int, i: int, world: str) -> Array:
    """Read only the observed path without materializing either scoring panel."""
    return load(folder, site, i, world, observed=True)


def read(folder: Path, site: int, i: int, world: str) -> tuple[Array, Array]:
    return factual(folder, site, i, world), load(folder, site, i, world, observed=False)


def generate(folder: Path, site: int, i: int) -> None:
    req = _request(site, i)
    file = folder / f"{site}-{i}.npz"
    if not file.exists():
        fact = draw(req, site, i, 0)[:, None]
        truth = np.empty((2, DRAWS if i >= WARM else 0, len(plans(req)), 16, 3, 8))
        for j in range(truth.shape[1]):
            truth[:, j] = batched(req, site, i, j + 1)
        arrays = {
            world + suffix: values[k]
            for k, world in enumerate(WORLDS)
            for suffix, values in (("_factual", fact), ("_truth", truth))
        }
        checks: dict[str, Any] = {
            name + "_sha": hashlib.sha256(value.tobytes()).hexdigest()
            for name, value in arrays.items()
        }
        tmp = file.with_suffix(".tmp.npz")
        np.savez_compressed(tmp, key=key(req), **arrays, **checks)
        tmp.replace(file)
    for world in WORLDS:
        read(folder, site, i, world)


def corpus(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for site in SITES:
        for i in range(WARM + STEPS):
            generate(folder, site, i)
        print(site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    corpus(parser.parse_args().output)
