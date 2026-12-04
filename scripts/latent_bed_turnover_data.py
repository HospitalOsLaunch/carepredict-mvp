"""Disjoint synthetic hospital shifts, independent cleaning meter and fitted flow readouts."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from heapq import heapify, heapreplace
from typing import Any

import numpy as np

from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import (
    BedTurnover,
    Candidate,
    CleaningPriority,
    DirtyBed,
    Readout,
    ScenarioRequest,
)
from hospitalos.latent_world.scenarios import (
    Array,
    available_staff,
    initial_state,
    latent_path,
    readout_features,
    transfer_features,
    work_features,
)
from scripts.latent_flow_benchmark import make_requests, meter, regress

READOUTS: tuple[Readout, ...] = ("work_only", "full_state", "no_latent")
TRAIN_SITES = range(2000, 2016)
TEST_SITES = range(2300, 2332)


def redate(value: Any, delta: timedelta) -> Any:
    if isinstance(value, datetime):
        return value + delta
    if isinstance(value, dict):
        return {key: redate(v, delta) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redate(v, delta) for v in value]
    return value


def shifts(site: int, *, training: bool | None = None) -> Iterator[ScenarioRequest]:
    if training is None:
        training = site in TRAIN_SITES
    stream = 778 if training else 889
    rng = np.random.default_rng([site, stream, 17])
    for i, base in enumerate(make_requests(site, 8, stream, nodes=2)):
        # The upstream generator encodes a site index in its dates. Keep disjoint
        # identifiers but place fitted data before calibration and held-out data after.
        origin_at = datetime(2026, 2 if training else 6, 1, 8, tzinfo=UTC) + timedelta(
            days=site % 16, hours=5 * i
        )
        body = redate(base.model_dump(), origin_at - base.origin.at)
        base = ScenarioRequest.model_validate(body)
        tasks = []
        durations = {}
        for ward in base.origin.wards:
            durations[ward.id] = float(rng.integers(22, 59))
            vacant = ward.beds - int(base.origin.history[-1].wards[ward.id].occupied)
            count = rng.binomial(vacant, rng.uniform(0.25, 0.85))
            for j in range(count):
                tasks.append(
                    DirtyBed(
                        bed_id=f"bed-{j}",
                        unit_id=ward.id,
                        dirty_since=origin_at - timedelta(minutes=int(rng.integers(12, 88))),
                    )
                )
        teams = int(rng.integers(1, 3))
        tasks.sort(key=lambda t: (t.dirty_since, t.unit_id, t.bed_id))
        for j in range(min(teams, len(tasks))):
            if rng.random() < 0.65:
                tasks[j] = tasks[j].model_copy(
                    update={
                        "started_at": origin_at - timedelta(minutes=8),
                        "expected_ready_at": origin_at
                        + timedelta(minutes=int(rng.integers(4, 36))),
                    }
                )
        cleaning = BedTurnover(
            observed_at=origin_at,
            available_at=origin_at,
            jobs=tuple(tasks),
            service_minutes=durations,
            teams=teams,
        )
        plans = []
        for ward in base.origin.wards:
            p = CleaningPriority(unit_id=ward.id, start_min=0, end_min=120)
            plans.append(Candidate(id=f"clean-{ward.id}", cleaning_priority=p))
        move = Move(source="U0", target="U1", start_min=0, end_min=120, fte=1)
        limits = {
            u: t.model_copy(update={"minimum_nurses": 2.0}) for u, t in base.thresholds.items()
        }
        base = base.model_copy(update={"thresholds": limits})
        try:
            base.check_plan((move,))
        except ValueError as error:
            if "below its declared minimum" not in str(error) and "exceed the donor" not in str(
                error
            ):
                raise
        else:
            plans.extend(
                (
                    Candidate(id="nurse", moves=(move,)),
                    Candidate(
                        id="combined", moves=(move,), cleaning_priority=plans[-1].cleaning_priority
                    ),
                )
            )
        yield ScenarioRequest.model_validate(
            {**base.model_dump(), "plans": plans, "bed_turnover": cleaning, "samples": 32}
        )


def eight_hours(req: ScenarioRequest) -> ScenarioRequest:
    # A second, separately issued synthetic four-hour bulletin is part of the H8 input.
    rng = np.random.default_rng([req.seed, 818])
    context = {}
    for u, b in req.context.items():
        update = {}
        for k in ("programmed_activity", "weather_anomaly", "gathering_activity"):
            first = getattr(b, k)
            second = np.clip(
                first[-1] * np.exp(-np.arange(1, 9) / 4) + rng.normal(0, 0.35, 8), -3, 3
            )
            update[k] = (*first, *second.tolist())
        context[u] = b.model_copy(update=update)
    return ScenarioRequest.model_validate(
        {**req.model_dump(), "context": context, "horizon_hours": 8}
    )


class CleaningMeter:
    """Independent continuous-time job calendar. Releases occur inside the half-hour.

    Within-ward ordinal draws stay paired across plans; changing dispatch changes
    the selected bed, never the available crews or the duration assigned to a job.
    """

    def __init__(self, req: ScenarioRequest, priority: CleaningPriority | None, seed: int):
        t = req.bed_turnover
        assert t is not None and req.origin.lag_minutes == 0
        units = tuple(w.id for w in req.origin.wards)
        self.preferred = units.index(priority.unit_id) if priority else -1
        self.start, self.end = (priority.start_min, priority.end_min) if priority else (0.0, 0.0)
        confirmed = t.confirmed_priority
        self.inherited = (
            (
                units.index(confirmed.unit_id),
                (confirmed.start_at - req.origin.at).total_seconds() / 60,
                (confirmed.end_at - req.origin.at).total_seconds() / 60,
            )
            if confirmed
            else (-1, 0.0, 0.0)
        )
        self.rng = [np.random.default_rng([seed, j, 935]) for j in range(len(units))]
        self.service = [t.service_minutes[u] for u in units]
        self.pending: list[tuple[float, int, float]] = []
        self.finishes: list[tuple[float, int]] = []
        for job in sorted(t.jobs, key=lambda v: (v.dirty_since, v.unit_id, v.bed_id)):
            j = units.index(job.unit_id)
            if job.expected_ready_at is not None:
                self.finishes.append(
                    ((job.expected_ready_at - t.observed_at).total_seconds() / 60, j)
                )
            else:
                self.pending.append(
                    (
                        (job.dirty_since - t.observed_at).total_seconds() / 60,
                        j,
                        self.service[j] * self.rng[j].uniform(0.65, 1.35),
                    )
                )
        self.servers = [x for x, _ in self.finishes] + [0.0] * (t.teams - len(self.finishes))
        heapify(self.servers)

    def __call__(self, step: int, exits: Array) -> Array:
        lo, hi = step * 30.0, (step + 1) * 30.0
        for j, n in enumerate(exits):
            for arrival, service in self.rng[j].random((int(n), 2)):
                self.pending.append(
                    (lo + 30 * arrival, j, self.service[j] * (0.65 + 0.7 * service))
                )
        while self.pending:
            at = max(lo, self.servers[0], min(x[0] for x in self.pending))
            if at >= hi:
                break
            eligible = [i for i, x in enumerate(self.pending) if x[0] <= at]
            prior, first, last = self.inherited
            preferred = (
                self.preferred
                if self.start <= at < self.end
                else (prior if first <= at < last else -1)
            )
            next_job = min(
                eligible,
                key=lambda i: (
                    preferred >= 0 and self.pending[i][1] != preferred,
                    self.pending[i][0],
                    self.pending[i][1],
                ),
            )
            _, unit, duration = self.pending.pop(next_job)
            heapreplace(self.servers, at + duration)
            self.finishes.append((at + duration, unit))
        self.finishes = [f for f in self.finishes if f[0] > hi]
        blocked = np.zeros(len(exits))
        for _, u, _ in self.pending:
            blocked[u] += 1
        for _, u in self.finishes:
            blocked[u] += 1
        return blocked


def realized(req: ScenarioRequest, plan: Candidate | None, seed: int) -> Array:
    return meter(
        req,
        plan.moves if plan else (),
        seed,
        CleaningMeter(req, plan.cleaning_priority if plan else None, seed),
        plan.departure_offer_ids if plan else (),
    )[0]


TurnoverCase = tuple[ScenarioRequest, tuple[Move, ...], Array]


def turnover_fit_cases() -> Iterator[TurnoverCase]:
    for site in TRAIN_SITES:
        for i, req in enumerate(shifts(site)):
            menu = [None, *req.plans]
            plan = menu[(i + site) % len(menu)]
            moves = plan.moves if plan else ()
            path = realized(req, plan, 810000 + site * 64 + i)
            yield req, moves, path


def fit_turnover_heads(
    model: GraphWorld,
    cases: Iterable[TurnoverCase] | None = None,
    modes: tuple[Readout, ...] = READOUTS,
) -> dict[str, Any]:
    rows = turnover_fit_cases() if cases is None else cases
    return fit_paths(
        ((req, moves, path, latent_path(model, req, moves)) for req, moves, path in rows), modes
    )


def fit_paths(
    cases: Iterable[tuple[ScenarioRequest, tuple[Move, ...], Array, Array]],
    modes: tuple[Readout, ...],
) -> dict[str, Any]:
    """Fit the same physical readouts to ordinary or plan-conditioned graph paths."""
    admit_rows: list[Array] = []
    work_rows: list[Array] = []
    for req, moves, path, forecast in cases:
        staff = available_staff(req, moves)
        beds = np.array([w.beds for w in req.origin.wards], dtype=float)
        prev = initial_state(req)
        for h, row in enumerate(path):
            q, occ, work, arrivals, admitted, exits, blocked, _ = row.T
            possible = np.minimum(prev[:, 0] + arrivals, beds - prev[:, 1] + exits - blocked)
            af = transfer_features(staff[h], prev[:, 2], beds, forecast[h, :, 2])
            wf = work_features(prev[:, 2], occ, q, admitted, staff[h], beds, forecast[h, :, 2])
            admit_rows.append(
                np.column_stack(
                    (readout_features(af, forecast[h], beds, "full_state"), possible, admitted)
                )
            )
            work_rows.append(
                np.column_stack(
                    (readout_features(wf, forecast[h], beds, "full_state"), work / beds, beds)
                )
            )
            prev = row[:, :3]
    a, w = np.vstack(admit_rows), np.vstack(work_rows)
    result: dict[str, Any] = {}
    # The three nested fits see identical factual targets, including identical beds and shifts.
    for mode in modes:
        a_width, w_width = {"full_state": (6, 9), "work_only": (4, 7), "no_latent": (3, 6)}[mode]
        xa, xw = a[:, :a_width], w[:, :w_width]
        admit = regress(xa, a[:, -1], a[:, -2], True)
        care = np.linalg.lstsq(xw, w[:, -2], rcond=None)[0]
        noise = np.sqrt(np.mean(((xw @ care - w[:, -2]) * w[:, -1]) ** 2))
        result[mode] = {"admit": admit.tolist(), "work": care.tolist(), "noise": float(noise)}
    return result
