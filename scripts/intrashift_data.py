"""Synthetic mid-shift changes and independent stock-conditioned action comparisons.

The maintenance stream is continuous for eight hours. Each decision vignette has its
own synthetic stays, bookings, cleaning details and bulletin. Only the public aggregate
history, latest stocks, site layout and inherited staffing windows follow the stream.
Counterfactual plans never feed back into it or into later comparison vignettes.
"""

from __future__ import annotations

import argparse
import hashlib
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from hospitalos.latent_world.contract import Frame, Reading
from hospitalos.latent_world.scenario_contract import (
    Candidate,
    CleaningPriority,
    ScenarioRequest,
    Stay,
)
from hospitalos.latent_world.scenarios import Array, available_staff
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import make_requests, meter
from scripts.latent_regime_data import PeerPressure, batched, incoming, source_key
from scripts.latent_resource_training_data import build_request, calendar, plans

SITES = range(12100, 12112)
PANELS = ("off_on", "on_off", "always_off", "always_on")
WARM = 6
SWITCH = 4
TICKS = (4, 5, 6, 8, 12, 16)
DRAWS = 32
DAY = datetime(2026, 11, 30, 8, tzinfo=UTC)
HALF = timedelta(minutes=30)


def active(panel: str, k: int) -> bool:
    if panel not in PANELS:
        raise ValueError("Unknown development panel")
    return (
        panel == "always_on"
        or (panel == "on_off" and k < SWITCH)
        or (panel == "off_on" and k >= SWITCH)
    )


@lru_cache(maxsize=2)
def templates(site: int) -> tuple[ScenarioRequest, ...]:
    if site not in SITES:
        raise ValueError("Unknown development site")
    return tuple(make_requests(site, WARM + 17, 1201, nodes=3))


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
    raw["shared_resources"]["compare_priorities"] = [w.id for w in req.origin.wards]
    return ScenarioRequest.model_validate(raw)


@lru_cache(maxsize=96)
def _origin(site: int, day: int) -> ScenarioRequest:
    if not -WARM <= day <= 0:
        raise ValueError("Unknown development day")
    base = templates(site)[WARM + day]
    raw = redate(base.model_dump(), DAY + timedelta(days=day) - base.origin.at)
    for stay in raw["stays"]:
        stay["id"] = f"D{WARM + day}-{stay['id']}"
    return build(site, WARM + day, raw, None)


def origin(site: int, day: int) -> ScenarioRequest:
    return _origin(site, day).model_copy(deep=True)


@lru_cache(maxsize=128)
def _observed(site: int, day: int, panel: str) -> Array:
    req = _origin(site, day)
    i = WARM + day
    seed = site * 10000 + i * 100
    departures = calendar(req, site, i, 0).dispatch(None)[0]
    # An activation starts with empty peer memory. A deactivation removes the
    # offset immediately. The pressure of this cell can only affect later ones.
    links = incoming(req)
    pressure = PeerPressure(links)
    k = day * req.steps

    def offset(beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array) -> Array:
        nonlocal k, pressure
        enabled = active(panel, k)
        k += 1
        if not enabled:
            pressure = PeerPressure(links)
            return np.zeros(len(beds))
        return pressure(beds, staff, blocked, arrivals, exits)

    path, _ = meter(
        req,
        (),
        seed,
        CleaningMeter(req, None, seed),
        realized_hours=departures,
        admission_offset=offset,
    )
    check_conservation(req, path)
    return path


def observed(site: int, day: int, panel: str) -> Array:
    return _observed(site, day, panel).copy()


def probe(site: int, tick: int, prefix: Array) -> ScenarioRequest:
    """Synchronized aggregate census only. Never import the regime or future outcomes."""
    start = _origin(site, 0)
    if not 1 <= tick <= start.steps or prefix.shape != (tick, 3, 8):
        raise ValueError("Require exactly the observed prefix")
    check_conservation(start, prefix)
    if np.any(np.delete(prefix, 2, axis=-1) % 1):
        raise ValueError("Counts must be integral")
    at = DAY + tick * HALF
    base = templates(site)[WARM + tick]
    raw = redate(base.model_dump(), at - base.origin.at)
    o = start.origin
    history = list(o.history)
    staff = available_staff(start, ())
    for k, row in enumerate(prefix):
        t = DAY + (k + 1) * HALF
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
        rng = np.random.default_rng([site, tick, j, 1204])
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


def validate(req: ScenarioRequest, site: int, tick: int) -> None:
    if (
        site not in SITES
        or not 1 <= tick <= 16
        or req.origin.hospital_id != f"S{site}"
        or req.origin.at != DAY + tick * HALF
        or req.seed != site * 100 + 32 + tick
        or req.horizon_hours != 8
    ):
        raise ValueError("Unexpected decision origin")


def truth(site: int, tick: int, req: ScenarioRequest, enabled: bool) -> Array:
    validate(req, site, tick)
    # Episodes 0..6 and draw zero are factual only. Episodes 33..48 and
    # draws 1..32 supply independent paired synthetic evaluation futures.
    return np.stack([batched(req, site, 32 + tick, k)[int(enabled)] for k in range(1, DRAWS + 1)])


def file_for(folder: Path, site: int, panel: str, tick: int) -> Path:
    if site not in SITES or panel not in PANELS or tick not in TICKS:
        raise ValueError("Unknown comparison")
    return folder / f"{site}-{panel}-{tick}.npz"


@lru_cache(maxsize=1)
def version() -> bytes:
    return hashlib.sha256(Path(__file__).read_bytes() + source_key()).digest()


def key(req: ScenarioRequest, panel: str, tick: int) -> str:
    h = hashlib.sha256(version())
    h.update(f"{panel}/{tick}/{active(panel, tick)}".encode())
    h.update(req.model_dump_json().encode())
    return h.hexdigest()


def controls(folder: Path, site: int, panel: str, tick: int, req: ScenarioRequest) -> Array:
    validate(req, site, tick)
    with np.load(file_for(folder, site, panel, tick), allow_pickle=False) as data:
        values: Array = data["truth"]
        if (
            data["key"].item() != key(req, panel, tick)
            or data["sha256"].item() != hashlib.sha256(values.tobytes()).hexdigest()
            or values.shape != (DRAWS, len(plans(req)), 16, 3, 8)
            or not np.isfinite(values).all()
            or np.any(values < 0)
        ):
            raise ValueError("Invalid or stale synthetic decision controls")
    for j in range(len(plans(req))):
        check_conservation(req, values[:, j].swapaxes(0, 1))
        np.testing.assert_array_equal(values[:, j, ..., 3], values[:, 0, ..., 3])
    return values


def generate(folder: Path, site: int, panel: str, tick: int, req: ScenarioRequest) -> None:
    file = file_for(folder, site, panel, tick)
    if not file.exists():
        values = truth(site, tick, req, active(panel, tick))
        tmp = file.with_suffix(".tmp.npz")
        np.savez_compressed(
            tmp,
            truth=values,
            key=key(req, panel, tick),
            sha256=hashlib.sha256(values.tobytes()).hexdigest(),
        )
        tmp.replace(file)
    controls(folder, site, panel, tick, req)


def corpus(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for site in SITES:
        for panel in PANELS:
            path = observed(site, 0, panel)
            for tick in TICKS:
                generate(folder, site, panel, tick, probe(site, tick, path[:tick]))
        print(site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    corpus(parser.parse_args().output)
