"""Fresh synthetic sites and independent joint-service outcomes for MAIN-H4-09."""

from __future__ import annotations

import argparse
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.scenario_contract import CleaningPriority, ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.latent_bed_turnover_data import CleaningMeter, eight_hours, shifts
from scripts.latent_flow_benchmark import meter

TRAIN = range(9100, 9124)
SELECT = range(9200, 9206)
DEV = range(9300, 9312)
KINDS = ("transport", "smr")


@dataclass(frozen=True)
class Plan:
    name: str
    moves: tuple[Move, ...] = ()
    cleaning: CleaningPriority | None = None
    priority: str | None = None


def plans(req: ScenarioRequest) -> list[Plan]:
    inv = req.shared_resources
    assert inv
    return [
        Plan("no_op"),
        *(Plan(f"auto-dispatch-{i}", priority=u) for i, u in enumerate(inv.compare_priorities)),
        *(Plan(p.id, p.moves, p.cleaning_priority) for p in req.plans),
    ]


def parameters(site: int, episode: int) -> tuple[float, float, float]:
    # Separate random streams for site parameters, observable histories and outcomes.
    rng = np.random.default_rng([site, episode, 907])
    return float(rng.uniform(0.15, 1.1)), float(rng.uniform(40, 100)), float(rng.uniform(150, 540))


def request(site: int, episode: int = 0) -> ScenarioRequest:
    if site not in (*TRAIN, *SELECT, *DEV) or not 0 <= episode < 4:
        raise ValueError("Unknown development origin")
    # Require one request in each ward. Select by census alone, before drawing outcomes.
    eligible = [
        r for r in shifts(site, training=site not in DEV) if len({s.unit_id for s in r.stays}) == 2
    ]
    return build_request(site, episode, eligible[episode])


def build_request(site: int, episode: int, base: ScenarioRequest) -> ScenarioRequest:
    """Attach resource conditions to an independently chosen two-ward census."""
    at = base.origin.at
    hospital = base.origin.hospital_id
    rng = np.random.default_rng([site, episode, 908])
    rate, transport, smr = parameters(site, episode)

    def stamp(m: float) -> datetime:
        return at + timedelta(minutes=m)

    def history(kind: str, scale: float, shape: float) -> list[dict[str, Any]]:
        rows = []
        for i, total in enumerate(scale * rng.weibull(shape, 96)):
            limit = rng.uniform(0.6, 2.2) * scale
            end = stamp(-1440 * (i + 2))
            rows.append(
                {
                    "hospital_id": hospital,
                    "operation_id": str(i),
                    "resource": kind,
                    "started_at": end - timedelta(minutes=float(min(total, limit))),
                    "observed_until": end,
                    "available_at": end,
                    "status": "completed" if total <= limit else "right_censored",
                }
            )
        return rows

    n = site + episode
    teams = ["T0", "T1"][: 1 + n % 2]
    beds = ["B0", "B1"][: 1 + (n // 2) % 2]
    assets: list[dict[str, Any]] = []
    active = []
    for kind, ids in zip(KINDS, (teams, beds), strict=True):
        for i, key in enumerate(ids):
            blocks = []
            if i == 0 and (kind == "transport" or n % 3 == 0):
                active.append({"asset_id": key, "started_at": stamp(-int(rng.integers(10, 160)))})
            elif rng.random() < 0.55:
                start = int(rng.choice([0, 30, 90]))
                blocks.append(
                    {
                        "start_at": stamp(start),
                        "end_at": stamp(start + int(rng.choice([60, 120, 240]))),
                        "reason": "confirmed",
                    }
                )
            assets.append({"kind": kind, "id": key, "blocks": blocks})
    bookings = []
    for w in base.origin.wards:
        for stay in [s for s in base.stays if s.unit_id == w.id][:2]:
            bookings.append(
                {
                    "stay_id": stay.id,
                    "ready_at": at,
                    "available_at": at,
                    "handoff_median_minutes": 10,
                    "transport_at": {
                        "compatible": teams,
                        "earliest_at": stamp(int(rng.integers(0, 90))),
                        "hold_minutes": "learned",
                    },
                    "smr_at": {"compatible": beds, "earliest_at": at, "hold_minutes": "learned"},
                }
            )
    days = [
        {
            "hospital_id": hospital,
            "day_utc": at.date() - timedelta(days=i + 2),
            "available_at": at,
            "counts": rng.poisson(rate, 24).tolist(),
        }
        for i in range(21)
    ]
    raw = {
        **base.model_dump(),
        "generate_plans": False,
        "samples": 64,
        "departure_bookings": bookings,
        "shared_resources": {
            "hospital_id": hospital,
            "available_at": at,
            "assets": assets,
            "compare_priorities": ["U0", "U1"],
        },
        "resource_learning": {
            "observed_at": at,
            "service_history": history("transport", transport, 1.7) + history("smr", smr, 1.35),
            "streams": [{"id": "outside", "transport": teams, "history": days}],
            "active": active,
            "waiting": [
                {"id": str(i), "stream_id": "outside", "ready_at": stamp(-10 * (i + 1))}
                for i in range((n // 2) % 3)
            ],
        },
    }
    return eight_hours(ScenarioRequest.model_validate(raw))


@dataclass(frozen=True)
class Job:
    key: str
    unit: str | None
    ready: float
    transport: float
    smr: float


@dataclass(frozen=True)
class Calendar:
    # With identical compatibility within each kind, a counter of return times
    # suffices. Unknown durations cannot start before the final protected end.
    teams: tuple[float, ...]
    beds: tuple[float, ...]
    jobs: tuple[Job, ...]

    def dispatch(self, priority: str | None) -> tuple[dict[str, float], Array]:
        teams = list(self.teams)
        beds = list(self.beds)
        pending = list(self.jobs)
        exits = {}
        times = np.arange(30, 481, 30)
        free = np.stack(
            [np.sum(np.asarray(pool)[:, None] < times, axis=0) for pool in (teams, beds)], axis=1
        )
        clock = 0.0
        while pending:
            # Earliest feasible time per job, then priority among currently feasible jobs.
            def rank(j: Job, now: float = clock) -> tuple[float, bool, float, str]:
                return (
                    max(now, j.ready, min(teams), min(beds) if j.unit else 0.0),
                    priority is not None and j.unit != priority,
                    j.ready,
                    j.key,
                )

            job = min(pending, key=rank)
            clock = rank(job)[0]
            pending.remove(job)
            teams[teams.index(min(teams))] = clock + job.transport
            free[:, 0] -= (clock < times) & (times <= clock + job.transport)
            if job.unit:
                beds[beds.index(min(beds))] = clock + job.smr
                free[:, 1] -= (clock < times) & (times <= clock + job.smr)
                exits[job.key] = clock / 60
        if np.any(free < 0):
            raise ValueError("Overallocated oracle capacity")
        return exits, (free == 0).astype(float)


def calendar(req: ScenarioRequest, site: int, episode: int, draw: int) -> Calendar:
    inv, data = req.shared_resources, req.resource_learning
    assert inv and data
    rate, transport, smr = parameters(site, episode)
    rng = np.random.default_rng([site, episode, draw, 909])

    def service(kind: str, age: float = 0.0) -> float:
        scale, shape = (transport, 1.7) if kind == "transport" else (smr, 1.35)
        return float(scale * ((age / scale) ** shape + rng.exponential()) ** (1 / shape) - age)

    active = {a.asset_id: (req.origin.at - a.started_at).total_seconds() / 60 for a in data.active}
    pools: dict[str, list[float]] = {k: [] for k in KINDS}
    for a in sorted(inv.assets, key=lambda a: a.id):
        end = max(((b.end_at - req.origin.at).total_seconds() / 60 for b in a.blocks), default=0.0)
        pools[a.kind].append(service(a.kind, active[a.id]) if a.id in active else end)
    units = {s.id: s.unit_id for s in req.stays}
    jobs = [
        Job(
            b.stay_id,
            units[b.stay_id],
            (b.opens_at(()) - req.origin.at).total_seconds() / 60
            + float(rng.exponential(b.handoff_median_minutes / np.log(2))),
            service("transport"),
            service("smr"),
        )
        for b in sorted(req.departure_bookings, key=lambda b: b.stay_id)
    ]
    times = [(w.ready_at - req.origin.at).total_seconds() / 60 for w in data.waiting]
    times.extend(rng.uniform(0, 1440, rng.poisson(rate * 24)).tolist())
    jobs.extend(Job(f"@{i}", None, t, service("transport"), 0.0) for i, t in enumerate(times))
    return Calendar(tuple(pools["transport"]), tuple(pools["smr"]), tuple(jobs))


def outcomes(
    req: ScenarioRequest, site: int, episode: int, draws: int, menu: list[Plan]
) -> tuple[Array, Array]:
    if req.horizon_hours != 8:
        raise ValueError("Slice H4 from the same H8 realization")
    paths = []
    risks = []
    for i in range(draws):
        seed = site * 10000 + episode * 1000 + i
        clock = calendar(req, site, episode, i)
        for p in menu:
            exits, risk = clock.dispatch(p.priority)
            path, _ = meter(
                req, p.moves, seed, CleaningMeter(req, p.cleaning, seed), realized_hours=exits
            )
            paths.append(path)
            risks.append(risk)
    return (
        np.stack(paths).reshape(draws, len(menu), 16, 2, 8),
        np.stack(risks).reshape(draws, len(menu), 16, 2),
    )


def split(site: int) -> tuple[int, int]:
    # Episodes and independent futures per plan, fixed before comparison.
    if site in TRAIN:
        return 4, 3
    if site in SELECT:
        return 2, 8
    if site in DEV:
        return 1, 128
    raise ValueError("Unknown split")


def fingerprint(req: ScenarioRequest) -> str:
    h = hashlib.sha256(req.model_dump_json().encode())
    for name in (Path(__file__).name, "latent_bed_turnover_data.py", "latent_flow_benchmark.py"):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.hexdigest()


def corpus(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for site in (*TRAIN, *SELECT, *DEV):
        episodes, draws = split(site)
        for e in range(episodes):
            req = request(site, e)
            dest = folder / f"{site}-{e}.npz"
            if dest.exists():
                read(folder, site, e, req)
                continue
            paths, risk = outcomes(req, site, e, draws, plans(req))
            tmp = dest.with_suffix(".tmp.npz")
            np.savez_compressed(tmp, paths=paths, risk=risk, key=fingerprint(req))
            tmp.replace(dest)
        print(site, flush=True)


def read(folder: Path, site: int, episode: int, req: ScenarioRequest) -> tuple[Array, Array]:
    episodes, draws = split(site)
    with np.load(folder / f"{site}-{episode}.npz", allow_pickle=False) as data:
        paths, risk = data["paths"], data["risk"]
        shape = (draws, len(plans(req)), 16, 2)
        if (
            not 0 <= episode < episodes
            or data["key"].item() != fingerprint(req)
            or paths.shape != (*shape, 8)
            or risk.shape != shape
            or not np.isfinite(paths).all()
            or not np.isin(risk, [0, 1]).all()
        ):
            raise ValueError("Stale or invalid synthetic outcomes")
        return paths, risk


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    corpus(parser.parse_args().output)
