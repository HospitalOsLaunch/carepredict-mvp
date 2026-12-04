"""Independent synthetic ward counter: 15-minute physical ticks and shared innovations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray

from hospitalos.latent_world.contract import Commitment, Edge, Frame, Move, Origin, Reading, Ward
from hospitalos.latent_world.model import HISTORY

Array = NDArray[np.float64]
START = datetime(2026, 1, 1, 8, tzinfo=UTC)


@dataclass
class Batch:
    history: Array
    static: Array
    graph: Array
    inherited: Array
    action: Array
    durations: Array
    target: Array
    beds: Array
    nurses: Array
    rates: Array

    def origin(self, i: int, site: int, at: datetime) -> Origin:
        names = [f"U{n}" for n in range(self.beds.shape[1])]
        wards = tuple(
            Ward(
                id=u,
                beds=int(self.beds[i, n]),
                nurses=self.nurses[i, n],
                arrivals_per_hour=self.rates[i, n],
            )
            for n, u in enumerate(names)
        )
        edges = tuple(
            Edge(source=v, target=u, weight=self.graph[i, n, m])
            for n, u in enumerate(names)
            for m, v in enumerate(names)
            if self.graph[i, n, m] > 0
        )
        history = []
        for k, obs in enumerate(self.history[i]):
            t = at - timedelta(minutes=30 * (HISTORY - 1 - k))
            rows = {}
            for n, u in enumerate(names):
                q, o, b, a, staff = obs[n] * self.beds[i, n]
                rows[u] = Reading(
                    waiting=float(round(q)),
                    occupied=float(round(o)),
                    nursing_backlog_minutes=float(b * 30),
                    arrivals=float(round(a)),
                    staffing_delta=float(staff / 4),
                )
            history.append(Frame(at=t, available_at=t, wards=rows))
        return Origin(
            hospital_id=f"S{site}",
            at=at,
            configuration_available_at=at,
            wards=wards,
            edges=edges,
            history=tuple(history),
            commitments=tuple(
                Commitment(**m.model_dump(), commitment_id=f"confirmed-{j}", available_at=at)
                for j, m in enumerate(self.moves(i, self.inherited))
            ),
        )

    def moves(self, i: int, controls: Array) -> tuple[Move, ...]:
        series = controls[i] * self.beds[i] / 4
        nz = np.flatnonzero(np.abs(series).sum(1) > 1e-8)
        if not len(nz):
            return ()
        row = series[nz[0]]
        return (
            Move(
                source=f"U{row.argmin()}",
                target=f"U{row.argmax()}",
                start_min=15 * float(nz[0]),
                end_min=15 * float(nz[-1] + 1),
                fte=float(row.max()),
            ),
        )


def simulate_site(
    site: int,
    episodes: int,
    *,
    stream: int,
    dose: float | None = None,
    drift: bool = False,
    nodes: int = 4,
    paired_arrivals: bool = False,
) -> Batch:
    """Use paired_arrivals for action contrasts with common exogenous innovations."""
    r = np.random.default_rng([12289, site, stream])
    layout = np.random.default_rng([7951, site])
    beds = np.tile(layout.integers(9, 18, nodes), (episodes, 1)).astype(float)
    nurses = np.tile(layout.uniform(2.3, 4.5, nodes), (episodes, 1))
    rates = np.tile(layout.uniform(1.8, 4.2, nodes), (episodes, 1))
    graph = np.zeros((episodes, nodes, nodes))
    order = layout.permutation(nodes)
    for a, b in zip(order, np.roll(order, 1), strict=True):
        graph[:, a, b] = layout.uniform(0.4, 0.95)
        graph[:, b, a] = layout.uniform(0.4, 0.95)
    edges = np.argwhere(graph[0] > 0)

    def pulse(fixed: float | None) -> Array:
        moves = np.zeros((episodes, 16, nodes))
        for i in range(episodes):
            source, target = edges[r.integers(len(edges))]
            start = int(r.integers(0, 5))
            end = int(r.integers(9, 17))
            amplitude = float(r.uniform(0.05, 1))
            if fixed is not None:
                amplitude = fixed
            moves[i, start:end, source] = -amplitude
            moves[i, start:end, target] = amplitude
        return moves

    inherited = pulse(None) * (r.random((episodes, 1, 1)) < 0.4)
    actions = pulse(dose)
    occupancy = np.floor(beds * r.uniform(0.48, 0.99, beds.shape))
    queue = r.integers(0, 9, beds.shape).astype(float)
    work = r.uniform(5, 100, beds.shape)
    phase = r.uniform(0, np.pi * 2, (episodes, 1))
    local = r.normal(0, 0.3, beds.shape)
    history = []
    future = []
    arrivals_two = np.zeros_like(queue)
    for k in range(2 * HISTORY + 16):
        t = k - 2 * HISTORY
        local = 0.81 * local + r.normal(0, 0.29, beds.shape)
        pulse_time = np.sin(phase + k * 0.19)
        net_pressure = np.einsum("bij,bj->bi", graph, queue / beds)
        mean = (
            rates
            * 0.25
            * np.exp(
                0.27 * pulse_time
                + 0.25 * local
                + 0.26 * np.minimum(net_pressure, 2)
                + (0.33 if drift else 0)
            )
        )
        if paired_arrivals:
            # Native Poisson sampling consumes a rate-dependent number of random
            # bits. Invert one shared uniform per cell, even after paths diverge.
            from scipy.stats import poisson  # type: ignore[import-untyped]

            arrivals = poisson.ppf(r.uniform(1e-12, 1.0, mean.shape), mean)
        else:
            arrivals = r.poisson(mean)
        staff = nurses if t < 0 else nurses + inherited[:, t] + actions[:, t]
        # Completions and admissions draw from separate exogenous uniform tapes;
        # random number consumption is independent of the chosen action.
        noise_exit = r.random(beds.shape)
        noise_admit = r.random(beds.shape)
        departures = np.minimum(
            occupancy,
            np.floor(
                np.maximum(0, (0.45 + 0.085 * occupancy) * staff / nurses - 0.006 * work)
                + noise_exit
            ),
        )
        after = occupancy - departures
        slots = np.maximum(0, 0.18 + 0.58 * staff + 0.15 * np.maximum(0, 3 - local) - 0.009 * work)
        admitted = np.minimum(
            np.minimum(queue + arrivals, beds - after), np.floor(slots + noise_admit)
        )
        occupancy = after + admitted
        queue = queue + arrivals - admitted
        work = np.maximum(
            0,
            0.76 * work
            + 1.8 * occupancy
            + 4.4 * admitted
            + 2.6 * queue
            + 9 * net_pressure
            - 7.9 * staff
            + r.normal(0, 2, beds.shape)
            + (5 if drift else 0),
        )
        arrivals_two += arrivals
        if k % 2 == 1:
            obs = np.stack((queue / beds, occupancy / beds, work / (30 * beds)), axis=-1)
            if t < 0:
                history.append(
                    np.concatenate(
                        (obs, (arrivals_two / beds)[..., None], np.zeros_like(queue)[..., None]), -1
                    )
                )
            else:
                future.append(obs)
            arrivals_two = np.zeros_like(queue)
    static = np.stack((beds / 20, nurses * 4 / beds, rates / beds), axis=-1)
    return Batch(
        np.stack(history, 1),
        static,
        graph,
        inherited * 4 / beds[:, None],
        actions * 4 / beds[:, None],
        np.full((episodes, 16), 0.25),
        np.stack(future, 1),
        beds,
        nurses,
        rates,
    )
