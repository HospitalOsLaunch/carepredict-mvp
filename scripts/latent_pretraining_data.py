"""Development generator with a separate one-team dispatch oracle and paired ward futures."""

from __future__ import annotations

from datetime import timedelta
from itertools import islice
from typing import Any

import numpy as np
import torch
from torch import Tensor

from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, available_staff, initial_state, latent_path
from scripts.latent_bed_turnover_data import CleaningMeter, TurnoverCase, shifts
from scripts.latent_flow_benchmark import meter

TRAIN = range(8500, 8516)
DEV = range(8600, 8608)
SELECT = range(8700, 8708)
# scale, shape in minutes. These generator parameters are never passed to the model.
SERVICE = (90.0, 1.7)
PENDING = (65.0, 1.4)


def request(site: int, training: bool, shift: int = 0) -> ScenarioRequest:
    if not 0 <= shift < 8 or site not in ((*TRAIN, *SELECT) if training else DEV):
        raise ValueError("Outside integrated development split")
    base = next(islice(shifts(site, training=training), shift, None))
    at = base.origin.at
    hospital = base.origin.hospital_id
    rng = np.random.default_rng([site, 813])

    def history(kind: str, law: tuple[float, float]) -> list[dict[str, Any]]:
        rows = []
        scale, shape = law
        for i, duration in enumerate(scale * rng.weibull(shape, 96)):
            end = at - timedelta(days=i + 2)
            censor = rng.uniform(45, 210)
            rows.append(
                {
                    "operation_id": str(i),
                    "hospital_id": hospital,
                    "resource": kind,
                    "started_at": end - timedelta(minutes=float(min(duration, censor))),
                    "observed_until": end,
                    "available_at": end,
                    "status": "completed" if duration <= censor else "right_censored",
                }
            )
        return rows

    rate = (0.15, 0.5, 0.9, 1.3)[site % 4]
    days = [
        {
            "hospital_id": hospital,
            "day_utc": at.date() - timedelta(days=i + 2),
            "available_at": at,
            "counts": rng.poisson(rate, 24).tolist(),
        }
        for i in range(21)
    ]
    if not base.stays:
        return base
    units = sorted({s.unit_id for s in base.stays})
    bookings = [
        {
            "stay_id": next(s.id for s in base.stays if s.unit_id == unit),
            "available_at": at,
            "ready_at": at,
            "handoff_median_minutes": 10,
            "transport_at": {"compatible": ["T"], "earliest_at": at, "hold_minutes": "learned"},
            "smr_at": {"requested_at": at - timedelta(minutes=30), "earliest_at": at},
        }
        for unit in units
    ]
    return ScenarioRequest.model_validate(
        {
            **base.model_dump(),
            "samples": 64,
            "generate_plans": False,
            "departure_bookings": bookings,
            "delay_learning": {"history": history("smr", PENDING)},
            "shared_resources": {
                "hospital_id": hospital,
                "available_at": at,
                "compare_priorities": units,
                "assets": [{"id": "T", "kind": "transport"}],
            },
            "resource_learning": {
                "observed_at": at,
                "service_history": history("transport", SERVICE),
                "active": [{"asset_id": "T", "started_at": at - timedelta(minutes=45)}],
                "streams": [{"id": "outside", "transport": ["T"], "history": days}],
            },
        }
    )


def truth(
    req: ScenarioRequest, site: int, seed: int, priority: str | None, plan: Candidate | None = None
) -> tuple[Array, Array]:
    # One independent calendar. Generate durations by job BEFORE sorting by priority.
    rng = np.random.default_rng([site, seed, 992])

    def residual(age: float, law: tuple[float, float]) -> float:
        scale, shape = law
        return float(scale * ((age / scale) ** shape + rng.exponential()) ** (1 / shape) - age)

    free = residual(45, SERVICE)
    units = {s.id: s.unit_id for s in req.stays}
    jobs = [
        (residual(30, PENDING) + rng.exponential(10 / np.log(2)), b.stay_id, residual(0, SERVICE))
        for b in req.departure_bookings
    ]
    rate = (0.15, 0.5, 0.9, 1.3)[site % 4]
    jobs.extend(
        (float(t), "", residual(0, SERVICE)) for t in rng.uniform(0, 1440, rng.poisson(rate * 24))
    )
    exits = {}
    while jobs:
        free = max(free, min(j[0] for j in jobs))
        chosen = min(
            (j for j in jobs if j[0] <= free),
            key=lambda j: (priority is not None and units.get(j[1]) != priority, j[0]),
        )
        jobs.remove(chosen)
        if chosen[1]:
            exits[chosen[1]] = free / 60
        free += chosen[2]
    return meter(
        req,
        plan.moves if plan else (),
        seed,
        CleaningMeter(req, plan.cleaning_priority if plan else None, seed),
        realized_hours=exits,
    )


def extra_cases(net: GraphWorld) -> tuple[list[TurnoverCase], tuple[Tensor, ...]]:
    cases: list[TurnoverCase] = []
    records = []
    for site in TRAIN:
        req = request(site, True)
        beds = np.asarray([w.beds for w in req.origin.wards], dtype=float)
        scale = beds[:, None] * np.array([1, 1, 30])
        latent = np.stack([latent_path(net, req, ()) / scale] * 3)
        staff = np.stack([4 * available_staff(req, ()) / beds] * 3)
        for j in range(4):
            paths = [truth(req, site, 900000 + site * 10 + j, p)[0] for p in (None, "U0", "U1")]
            cases.extend((req, (), path) for path in paths)
            obs = np.stack(paths) / (beds[:, None] * np.array([1, 1, 30, 1, 1, 1, 1, 1]))
            records.append((obs, latent, staff, initial_state(req) / scale, beds))
    return cases, tuple(
        torch.tensor(np.stack(c), dtype=torch.float32) for c in zip(*records, strict=True)
    )
