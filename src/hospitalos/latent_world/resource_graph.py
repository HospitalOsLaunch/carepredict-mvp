"""Experimental bipartite messages for synchronized shared-resource replays.

Only information available at decision time enters this encoder. Resource
logits are auxiliary predictions, never permission to allocate an asset.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any, NamedTuple

import numpy as np
import torch
from torch import Tensor, nn
from torch.nn import functional as F

from .contract import Move, path_tensors
from .model import GraphWorld
from .residual_delays import fit
from .resource_dynamics import fit_demand
from .scenario_contract import CleaningPriority, ScenarioRequest

VERSION = "resource-graph-v1"
# Columns 0:3 are one-hot transport, SMR, cleaning. Each asset is a capacity
# unit. The cleaning pool has its own team count. No identifier is a feature.
NODE = 15
EDGE = 7


class Inputs(NamedTuple):
    history: Tensor
    static: Tensor
    graph: Tensor
    inherited: Tensor
    moves: Tensor
    durations: Tensor
    resources: Tensor
    edges: Tensor


def overlap(left: float, right: float, start: float, end: float) -> float:
    return max(0.0, min(right, end) - max(left, start)) / (right - left)


def encode(
    req: ScenarioRequest,
    moves: tuple[Move, ...] = (),
    cleaning: CleaningPriority | None = None,
    priority: str | None = None,
) -> Inputs:
    inv, data, clean = req.shared_resources, req.resource_learning, req.bed_turnover
    at = req.origin.at
    if (
        not inv
        or not data
        or not clean
        or req.origin.lag_minutes
        or data.observed_at != at
        or clean.observed_at != at
        or req.delay_learning
        or any(
            b.offers
            or len(b.shared_slots()) != 2
            or any(slot.hold_minutes != "learned" for _, slot in b.shared_slots())
            for b in req.departure_bookings
        )
    ):
        raise ValueError(
            "Resource graph requires synchronized joint learned bookings and fixed cleaning"
        )
    wards = {w.id: i for i, w in enumerate(req.origin.wards)}
    if priority is not None and priority not in wards:
        raise ValueError("Unknown dispatch priority")
    assets = sorted(inv.assets, key=lambda a: a.id)
    index = {a.id: j for j, a in enumerate(assets)}
    if {a.kind for a in assets} != {"transport", "smr"}:
        raise ValueError("Require both transport and SMR")
    x, bounds = path_tensors(
        req.origin, moves, tuple(float(t) for t in range(30, 30 * req.steps + 1, 30))
    )
    steps = 2 * req.steps
    if bounds != tuple(range(1, steps, 2)) or not torch.all(x[5] == 0.25):
        raise ValueError("Experimental graph requires quarter-hour staffing boundaries")

    def minute(t: datetime) -> float:
        return (t - at).total_seconds() / 60

    nodes = np.zeros((steps, len(assets) + 1, NODE))
    edges = np.zeros((steps, len(wards), len(assets) + 1, EDGE))
    active = {a.asset_id: -minute(a.started_at) for a in data.active}
    laws = {
        kind: fit(
            sorted(
                (r for r in data.service_history if r.resource == kind),
                key=lambda r: r.operation_id,
            )
        )
        for kind in ("transport", "smr")
    }
    for j, asset in enumerate(assets):
        law = laws[asset.kind]
        nodes[:, j, int(asset.kind == "smr")] = 1
        nodes[:, j, 3] = 1
        nodes[:, j, 4:6] = [np.log1p(law.scale_minutes / 60), law.shape / 2]
        blocks = [(minute(b.start_at), minute(b.end_at)) for b in asset.blocks]
        last = max((b for _, b in blocks), default=0.0)
        for k in range(steps):
            t = k * 15
            # Known calendar, including future reservations that prevent a
            # service of unbounded duration from starting even in a free gap.
            nodes[k, j, 6] = sum(overlap(t, t + 15, a, b) for a, b in blocks)
            nodes[k, j, 7] = np.log1p(max(last - t, 0) / 60)
            nodes[k, j, 8] = sum(max(0.0, b - max(a, t)) for a, b in blocks) / 480
            if asset.id in active:
                age = active[asset.id]
                nodes[k, j, 9:12] = [1, np.log1p(age / 60), float(law.remaining(age, 0.5)) / 240]
    for stream in sorted(data.streams, key=lambda s: s.id):
        if set(stream.legs()) != {"transport"}:
            raise ValueError("Only external transport streams are represented")
        rates = fit_demand(stream).rates_utc
        waiting = [w for w in data.waiting if w.stream_id == stream.id]
        for ids in stream.legs().values():
            for asset_id in ids:
                j = index[asset_id]
                nodes[:, j, 12] += len(waiting) / len(ids)
                nodes[:, j, 13] += sum(-minute(w.ready_at) for w in waiting) / (60 * len(ids))
                for k in range(steps):
                    # Integrate the published rate over the part of the step
                    # that is not suspended, splitting at UTC hour boundaries.
                    start = at + timedelta(minutes=15 * k)
                    end = start + timedelta(minutes=15)
                    while start < end:
                        stop = min(
                            end,
                            start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
                        )
                        share = 1 - sum(
                            overlap(
                                minute(start), minute(stop), minute(p.start_at), minute(p.end_at)
                            )
                            for p in stream.suspensions
                        )
                        nodes[k, j, 14] += (
                            rates[start.hour]
                            * share
                            * (stop - start).total_seconds()
                            / (900 * len(ids))
                        )
                        start = stop
    units = {s.id: s.unit_id for s in req.stays}
    supports: dict[str, tuple[tuple[str, ...], ...]] = {}
    for booking in sorted(req.departure_bookings, key=lambda b: b.stay_id):
        unit = units[booking.stay_id]
        # Ward-level edges cannot preserve different joint supports across stays.
        support = tuple(tuple(sorted(slot.compatible)) for _, slot in booking.shared_slots())
        if supports.setdefault(unit, support) != support:
            raise ValueError("Require identical joint compatibility within each ward")
        opening = minute(booking.opens_at(()))
        for _, slot in booking.shared_slots():
            weight = 1 / len(slot.compatible)
            for asset_id in slot.compatible:
                edge = edges[:, wards[unit], index[asset_id]]
                edge[:, 0] = 1
                if unit == priority:
                    # A priority cannot act before any compatible request opens.
                    edge[opening < 15 * (1 + np.arange(steps)), 1] = 1
                edge[:, 2] += weight
                edge[:, 3] += weight * np.maximum(0.0, opening - 15 * np.arange(steps)) / 60
                edge[:, 4] += weight * booking.handoff_median_minutes / 60
    nodes[:, -1, 2] = 1
    nodes[:, -1, 3] = clean.teams
    inherited = clean.confirmed_priority
    for unit, i in wards.items():
        edge = edges[:, i, -1]
        edge[:, 0] = 1
        edge[:, 4] = clean.service_minutes[unit] / 60
        for job in clean.jobs:
            if job.unit_id != unit:
                continue
            if job.expected_ready_at is None:
                edge[:, 2] += 1
                edge[:, 3] += -minute(job.dirty_since) / 60
            else:
                edge[:, 5] += (
                    np.maximum(0.0, minute(job.expected_ready_at) - 15 * np.arange(steps)) / 60
                )
                edge[:, 6] += minute(job.expected_ready_at) > 15 * np.arange(steps)
        for k in range(steps):
            t = 15 * k
            # Proposed priority overrides inherited priority only while active.
            if inherited and inherited.unit_id == unit:
                a, b = minute(inherited.start_at), minute(inherited.end_at)
                edge[k, 1] = overlap(t, t + 15, a, b)
                if cleaning:
                    edge[k, 1] -= overlap(
                        t, t + 15, max(a, cleaning.start_min), min(b, cleaning.end_min)
                    )
            if cleaning and cleaning.unit_id == unit:
                edge[k, 1] += overlap(t, t + 15, cleaning.start_min, cleaning.end_min)
    return Inputs(
        x[0],
        x[1],
        x[2],
        x[3],
        x[4],
        x[5],
        torch.tensor(nodes[None], dtype=torch.float32),
        torch.tensor(edges[None], dtype=torch.float32),
    )


def stack(rows: list[Inputs]) -> Inputs:
    # Pad only the resource axis. All-zero edges send and receive no messages.
    size = max(x.resources.shape[2] for x in rows)
    return Inputs(
        torch.cat([x.history for x in rows]),
        torch.cat([x.static for x in rows]),
        torch.cat([x.graph for x in rows]),
        torch.cat([x.inherited for x in rows]),
        torch.cat([x.moves for x in rows]),
        torch.cat([x.durations for x in rows]),
        torch.cat([F.pad(x.resources, (0, 0, 0, size - x.resources.shape[2])) for x in rows]),
        torch.cat([F.pad(x.edges, (0, 0, 0, size - x.edges.shape[3])) for x in rows]),
    )


class ResourceGraph(nn.Module):
    """Frozen GraphWorld with recurrent resource states and learned two-way messages."""

    def __init__(self, base: GraphWorld, *, topology_only: bool = False):
        super().__init__()
        # Freezing and switching the adapter to eval must never mutate a
        # caller-owned graph that may still be updating its local weights.
        self.base = deepcopy(base).requires_grad_(False)
        self.topology_only = topology_only
        self._heads: str | None = None
        width = base.encoder.hidden_size
        hidden = 16
        self.request = nn.Sequential(nn.Linear(width + EDGE, hidden), nn.Tanh())
        self.resource = nn.GRUCell(NODE + hidden, hidden)
        out = nn.Linear(24, width)
        self.reply = nn.Sequential(nn.Linear(hidden + EDGE, 24), nn.Tanh(), out)
        self.risk = nn.Linear(hidden + 1, 1)
        # Begin at the previous ward dynamics before fitting the new messages.
        nn.init.zeros_(out.weight)
        nn.init.zeros_(out.bias)

    def bind(self, weights: dict[str, Any]) -> None:
        """Bind the fitted readouts once, when restoring this experimental bundle."""
        if self._heads is not None:
            raise ValueError("Readouts already bound")
        self._heads = json.dumps(weights, sort_keys=True, allow_nan=False)

    def matches(self, weights: dict[str, Any]) -> bool:
        return self._heads == json.dumps(weights, sort_keys=True, allow_nan=False)

    def forward(self, x: Inputs) -> tuple[Tensor, Tensor]:
        state = self.base.encode(x.history, x.static)
        nodes, edges = x.resources, x.edges
        if self.topology_only:
            # Matched control retains types, number of assets, compatibility
            # and priority, but no observed load, calendars or learned rates.
            nodes = F.pad(nodes[..., :3], (0, NODE - 3))
            edges = F.pad(edges[..., :2], (0, EDGE - 2))
        groups = nodes[:, 0, :, :2].transpose(1, 2)
        count = groups.sum(-1, keepdim=True)
        r = state.new_zeros((len(state), nodes.shape[2], self.resource.hidden_size))
        series = []
        risks = []
        for k in range(nodes.shape[1]):
            edge = edges[:, k]
            mask = edge[..., :1]
            ward = state.unsqueeze(2).expand(-1, -1, r.shape[1], -1)
            incoming = (mask * self.request(torch.cat((ward, edge), -1))).sum(1)
            features = torch.cat((nodes[:, k], incoming), -1)
            r = self.resource(features.flatten(0, 1), r.flatten(0, 1)).reshape_as(r)
            resource = r.unsqueeze(1).expand(-1, state.shape[1], -1, -1)
            message = (mask * self.reply(torch.cat((resource, edge), -1))).sum(2)
            dt = x.durations[:, k]
            state = self.base.transition(
                state, x.static, x.graph, x.inherited[:, k], x.moves[:, k], dt
            )
            state = state + dt[:, None, None] * message
            if k % 2:
                series.append(self.base.observe(state))
                risks.append(self.risk(torch.cat((groups @ r, count), -1)).squeeze(-1))
        return torch.stack(series, 1), torch.stack(risks, 1)
