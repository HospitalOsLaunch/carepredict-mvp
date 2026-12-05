"""Disjoint synthetic site cohorts for model selection, calibration and evaluation.

Only the evaluator knows the time-dependent pressure coefficient. Decision
vignettes retain observed aggregate stocks and dated staffing windows. They
resample individual case and resource metadata independently of the mechanism.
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

from hospitalos.latent_world.contract import Frame, Reading
from hospitalos.latent_world.scenario_contract import (
    Candidate,
    CleaningPriority,
    ScenarioRequest,
    Stay,
)
from hospitalos.latent_world.scenarios import Array, arrivals_design, available_staff, initial_state
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import SHAPE, make_requests, meter, quantile
from scripts.latent_regime_data import PeerPressure, incoming, source_key
from scripts.latent_resource_training_data import build_request, calendar, plans

TRAIN = range(13100, 13124)
CAL = range(13200, 13224)
TEST = range(13300, 13324)
STRESS = range(13400, 13412)
SITES = (*TRAIN, *CAL, *TEST, *STRESS)
WARM = 4
TICKS = (4, 9, 15)
DRAWS = 32
HALF = timedelta(minutes=30)
DATES = {
    k: datetime(2026, 11, d, 8, tzinfo=UTC)
    for k, d in (("train", 2), ("cal", 16), ("test", 30), ("stress", 30))
}


def split(site: int) -> str:
    for name, ids in (("train", TRAIN), ("cal", CAL), ("test", TEST), ("stress", STRESS)):
        if site in ids:
            return name
    raise ValueError("Unknown selection site")


def available_at(site: int) -> datetime:
    """Conservative release for all three controls, after the last H8 outcome."""
    return DATES[split(site)] + timedelta(hours=16)


def describe(site: int) -> dict[str, Any]:
    """Evaluator-only generator parameters. No family or amplitude enters the request."""
    group = split(site)
    rng = np.random.default_rng([site, 1301])
    kind = ("off", "on", "rising", "falling")[int(rng.integers(4))]
    start = int(rng.integers(2, 8))
    duration = int(rng.integers(5, 13))
    amplitude = float(rng.uniform(0.65, 1.55))
    if group == "stress":
        kind = "reversal"
    lo, hi = {
        "off": (0.0, 0.0),
        "on": (amplitude, amplitude),
        "rising": (0.0, amplitude),
        "falling": (amplitude, 0.0),
        "reversal": (amplitude, -amplitude),
    }[kind]
    return {"mechanism": kind, "start": start, "duration": duration, "before": lo, "after": hi}


@lru_cache(maxsize=128)
def schedule(site: int) -> tuple[float, ...]:
    d = describe(site)
    return tuple(
        float(
            d["before"]
            + (d["after"] - d["before"]) * np.clip((k - d["start"]) / d["duration"], 0, 1)
        )
        for k in range(32)
    )


def strength(site: int, k: int) -> float:
    return schedule(site)[max(0, k)]


def receipt(site: int, day: int, index: int) -> tuple[datetime, datetime] | None:
    """Chronology of the separate detailed labels, independent of their contents."""
    if not -WARM <= day <= 0 or not 0 <= index < 16:
        raise ValueError("Unknown factual interval")
    start = DATES[split(site)] + timedelta(days=day)
    end = start + (index + 1) * HALF
    rng = np.random.default_rng([site, WARM + day, index, 1302])
    if day < 0:
        return end, end
    outage = start + int(np.random.default_rng([site, 1303]).integers(3, 10)) * HALF
    if rng.random() < (0.10 if site in STRESS else 0.015):
        return None
    release = end + int(rng.choice([0, 0, 0, 1, 2])) * HALF
    recorded = release + int(rng.random() < 0.25) * HALF
    resume = outage + (10 if site in STRESS else 2) * HALF
    return release, resume if outage <= recorded < resume else recorded


@lru_cache(maxsize=2)
def templates(site: int) -> tuple[ScenarioRequest, ...]:
    split(site)
    # The shared priority menu requires a request in every participating ward.
    # Select on the initial observable census before generating any outcomes.
    eligible = tuple(
        r for r in make_requests(site, 42, 1304, nodes=3) if len({s.unit_id for s in r.stays}) == 3
    )
    if len(eligible) < WARM + 17:
        raise ValueError("Insufficient complete initial censuses")
    return eligible[: WARM + 17]


def build(site: int, i: int, raw: dict[str, Any], blocked: Array | None) -> ScenarioRequest:
    at = raw["origin"]["at"]
    raw["seed"] = site * 100 + i
    move = raw["plans"][1]["moves"]
    dirty = []
    durations = {}
    menu = []
    for j, ward in enumerate(raw["origin"]["wards"]):
        u = ward["id"]
        rng = np.random.default_rng([site, i, j, 1202])
        raw["thresholds"][u]["minimum_nurses"] = 2.0
        durations[u] = float(rng.integers(22, 59))
        vacant = ward["beds"] - int(raw["origin"]["history"][-1]["wards"][u]["occupied"])
        count = (
            int(blocked[j])
            if blocked is not None
            else int(rng.binomial(vacant, rng.uniform(0.25, 0.85)))
        )
        for k in range(count):
            dirty.append(
                {
                    "unit_id": u,
                    "bed_id": f"bed-{k}",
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
        "teams": int(np.random.default_rng([site, i, 1203]).integers(1, 3)),
        "service_minutes": durations,
        "jobs": dirty,
    }
    raw["plans"] = menu
    req = ScenarioRequest.model_validate(raw)
    nurse = Candidate.model_validate({"id": "nurse", "moves": move})
    try:
        req.check_plan(nurse.moves)
    except ValueError as exc:
        if not any(v in str(exc) for v in ("below its declared minimum", "exceed the donor")):
            raise
    else:
        menu.append(nurse)
    raw = build_request(site, i, req).model_dump()
    raw["plans"] = menu
    raw["samples"] = DRAWS
    # A ward can empty during the observed shift. Keep its stocks and cleaning
    # options, but do not invent a transport request or discard the site.
    participating = {s.unit_id for s in req.stays}
    raw["shared_resources"]["compare_priorities"] = [
        w.id for w in req.origin.wards if w.id in participating
    ]
    return ScenarioRequest.model_validate(raw)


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
    def __init__(self, site: int, k: int, req: ScenarioRequest, offset: Array | None = None):
        self.site = site
        self.k = k
        self.pressure = PeerPressure(incoming(req))
        if offset is not None:
            self.pressure.offset = offset.copy()

    def __call__(
        self, beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array
    ) -> Array:
        gain = strength(self.site, self.k)
        self.k += 1
        return np.asarray(gain * self.pressure(beds, staff, blocked, arrivals, exits))


@lru_cache(maxsize=64)
def _observed(site: int, day: int) -> Array:
    req = _origin(site, day)
    i = WARM + day
    seed = site * 10000 + i * 100
    path, _ = meter(
        req,
        (),
        seed,
        CleaningMeter(req, None, seed),
        realized_hours=calendar(req, site, i, 0).dispatch(None)[0],
        admission_offset=Law(site, 48 * day, req),
    )
    check_conservation(req, path)
    return path


def observed(site: int, day: int) -> Array:
    return _observed(site, day).copy()


def _offset(site: int, tick: int) -> Array:
    """Carry the lagged pressure of completed factual intervals into controls."""
    req = _origin(site, 0)
    pressure = PeerPressure(incoming(req))
    beds = np.array([w.beds for w in req.origin.wards], dtype=float)
    staff = available_staff(req, ())
    for j, row in enumerate(_observed(site, 0)[:tick]):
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
        rng = np.random.default_rng([site, tick, j, 1305])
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


def draw(req: ScenarioRequest, site: int, tick: int, number: int) -> Array:
    """Scalar reference using the original independent event meter."""
    i = 32 + tick
    seed = site * 10000 + i * 100 + number
    clock = calendar(req, site, i, number)
    offset = _offset(site, tick)
    return np.stack(
        [
            meter(
                req,
                p.moves,
                seed,
                CleaningMeter(req, p.cleaning, seed),
                realized_hours=clock.dispatch(p.priority)[0],
                admission_offset=Law(site, tick, req, offset),
            )[0]
            for p in plans(req)
        ]
    )


def batched(req: ScenarioRequest, site: int, tick: int, number: int) -> Array:
    """Vectorize the paired meter over plans, keeping one shared random tape."""
    i = 32 + tick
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
    cleaning = [CleaningMeter(req, p.cleaning, seed) for p in menu]
    q, occ, work = initial_state(req).T
    cohorts = np.empty((steps, len(menu), u))
    offsets = np.broadcast_to(_offset(site, tick), (len(menu), u)).copy()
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
        logit += strength(site, tick + h) * offsets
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


def file_for(folder: Path, site: int, tick: int) -> Path:
    if site not in SITES or tick not in TICKS:
        raise ValueError("Unknown control origin")
    return folder / f"{site}-{tick}.npz"


@lru_cache(maxsize=1)
def version() -> bytes:
    return hashlib.sha256(Path(__file__).read_bytes() + source_key()).digest()


def key(site: int, tick: int, req: ScenarioRequest) -> str:
    if req.origin.hospital_id != f"S{site}" or req.origin.at != DATES[split(site)] + tick * HALF:
        raise ValueError("Mismatched control origin")
    return hashlib.sha256(version() + req.model_dump_json().encode()).hexdigest()


def controls(folder: Path, site: int, tick: int, req: ScenarioRequest) -> Array:
    with np.load(file_for(folder, site, tick), allow_pickle=False) as data:
        values: Array = data["truth"]
        if (
            data["key"].item() != key(site, tick, req)
            or data["sha256"].item() != hashlib.sha256(values.tobytes()).hexdigest()
            or values.shape != (DRAWS, len(plans(req)), 16, 3, 8)
            or not np.isfinite(values).all()
            or np.any(values < 0)
        ):
            raise ValueError("Invalid or stale selection controls")
    for j in range(len(plans(req))):
        check_conservation(req, values[:, j].swapaxes(0, 1))
        np.testing.assert_array_equal(values[:, j, ..., 3], values[:, 0, ..., 3])
    return values


def generate(folder: Path, site: int, tick: int) -> None:
    req = probe(site, tick, observed(site, 0)[:tick])
    file = file_for(folder, site, tick)
    if not file.exists():
        x = np.stack([batched(req, site, tick, k) for k in range(1, DRAWS + 1)])
        tmp = file.with_suffix(".tmp.npz")
        np.savez_compressed(
            tmp, truth=x, key=key(site, tick, req), sha256=hashlib.sha256(x.tobytes()).hexdigest()
        )
        tmp.replace(file)
    y = controls(folder, site, tick, req)
    j = (site + tick) % DRAWS
    np.testing.assert_array_equal(y[j], draw(req, site, tick, j + 1))


def corpus(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for site in SITES:
        for tick in TICKS:
            generate(folder, site, tick)
        print(site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    corpus(parser.parse_args().output)
