"""Optional admission residuals for paired synthetic replays.

The network only sees events already processed by the current simulation
step. Physical feasibility, departures, staffing and cleaning stay upstream.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import numpy as np
import torch
from numpy.typing import NDArray
from torch import Tensor, nn

from .contract import path_tensors
from .model import GraphWorld
from .scenario_contract import ScenarioRequest

Array = NDArray[np.float64]
Kind = Literal["graph", "local", "linear"]
VERSION = "admission-residual-lag1-v2"
FEATURES = 8
WIDTH = 12
LIMIT = 2.0


def fingerprint(weights: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(weights, sort_keys=True, allow_nan=False).encode()).hexdigest()


def inputs(
    beds: Array,
    staff: Array,
    queue: Array,
    occupied: Array,
    work: Array,
    arrivals: Array,
    exits: Array,
    blocked: Array,
) -> Array:
    """Before admission, after arrivals, exits and cleaning. No same-step targets."""
    free = beds - occupied - blocked
    return np.stack(
        np.broadcast_arrays(
            staff * 4 / beds - 1,
            np.log1p(queue / beds),
            occupied / beds,
            work / (30 * beds),
            4 * arrivals / beds,
            4 * exits / beds,
            4 * blocked / beds,
            4 * free / beds,
        ),
        axis=-1,
    )


def context(req: ScenarioRequest, base: GraphWorld) -> tuple[Tensor, Tensor]:
    # The frozen encoder is local to each ward. Edges are directed, with
    # an additional symmetric link if two requests share compatible assets.
    x, _ = path_tensors(req.origin, (), (30.0,))
    with torch.no_grad():
        initial = base.encode(x[0], x[1])
    graph = x[2].clone()
    units = {w.id: i for i, w in enumerate(req.origin.wards)}
    ward = {s.id: units[s.unit_id] for s in req.stays}
    # Keep the transport/SMR pair together until comparing two requests.
    requests = [
        (ward[b.stay_id], {k: set(s.compatible) for k, s in b.shared_slots()})
        for b in req.departure_bookings
        if b.shared_slots()
    ]
    for i, (a, left) in enumerate(requests):
        for b, right in requests[:i]:
            if a == b:
                continue
            common = sum(bool(left[k] & right[k]) for k in left.keys() & right.keys())
            graph[0, a, b] += common
            graph[0, b, a] += common
    graph = graph / graph.sum(-1, keepdim=True).clamp_min(1.0)
    return initial, graph


class Residual(nn.Module):
    """One recurrent state per ward and draw, initialized by the frozen encoder."""

    def __init__(self, kind: Kind, width: int = 20):
        super().__init__()
        if kind not in ("graph", "local", "linear"):
            raise ValueError("Unknown residual architecture")
        self.kind = kind
        if kind == "linear":
            # A simple matched distributed-lag model, including peer inputs.
            self.out = nn.Linear(4 * FEATURES, 1)
        else:
            self.initial = nn.Linear(width, WIDTH)
            self.message = nn.Sequential(nn.Linear(FEATURES, WIDTH), nn.Tanh())
            self.cell = nn.GRUCell(FEATURES + WIDTH, WIDTH)
            self.out = nn.Linear(WIDTH, 1)
        nn.init.zeros_(self.out.weight)
        nn.init.zeros_(self.out.bias)

    def start(self, initial: Tensor) -> Tensor:
        previous = initial.new_zeros((*initial.shape[:2], FEATURES))
        hidden: Tensor = (
            initial.new_zeros((*initial.shape[:2], 2 * FEATURES))
            if self.kind == "linear"
            else self.initial(initial).tanh()
        )
        return torch.cat((previous, hidden), dim=-1)

    def step(self, x: Tensor, graph: Tensor, state: Tensor) -> tuple[Tensor, Tensor]:
        # A peer can only transmit a completed interval. Keep its last
        # pre-admission snapshot in the recurrent state, separately per draw.
        previous, state = state[..., :FEATURES], state[..., FEATURES:]
        if self.kind == "linear":
            present = torch.cat((x, graph @ previous), dim=-1)
            raw = self.out(torch.cat((present, state), dim=-1))
            state = 0.5 * (state + present)
        else:
            peers = graph @ self.message(previous)
            if self.kind == "local":
                peers = torch.zeros_like(peers)
            combined = torch.cat((x, peers), dim=-1)
            state = self.cell(combined.flatten(0, 1), state.flatten(0, 1)).reshape_as(state)
            raw = self.out(state)
        return torch.cat((x, state), dim=-1), LIMIT * torch.tanh(raw.squeeze(-1) / LIMIT)

    def forward(self, x: Tensor, initial: Tensor, graph: Tensor) -> Tensor:
        state = self.start(initial)
        result = []
        for t in x.unbind(1):
            state, delta = self.step(t, graph, state)
            result.append(delta)
        return torch.stack(result, 1)


@dataclass(frozen=True)
class SiteCorrection:
    """An independently calibrated site. A missing network denotes a constant offset."""

    base: GraphWorld
    heads_sha256: str
    hospital_id: str
    available_at: datetime
    name: str
    net: Residual | None
    scale: float
    decision_at: datetime | None = None

    def validate(self, req: ScenarioRequest, model: GraphWorld, weights: dict[str, Any]) -> None:
        if (
            model is not self.base
            or fingerprint(weights) != self.heads_sha256
            or req.origin.hospital_id != self.hospital_id
            or self.available_at > req.origin.at
            or (self.decision_at is not None and self.decision_at != req.origin.at)
            or req.flow_readout != "no_latent"
            or not req.shared_resources
            or not req.bed_turnover
            or req.origin.lag_minutes
            or req.shift_plan
            or not np.isfinite(self.scale)
            or abs(self.scale) > 3
        ):
            raise ValueError(
                "Require paired weights, site, prior history and synchronized shared replay"
            )

    def report(self) -> dict[str, Any]:
        return {
            "method": VERSION,
            **({"decision_at": self.decision_at.isoformat()} if self.decision_at else {}),
            "name": self.name,
            "scale": self.scale,
            "available_at": self.available_at.isoformat(),
            "heads_sha256": self.heads_sha256,
        }


class Paths:
    """A fresh instance per plan. No state survives the request or crosses draws."""

    def __init__(self, req: ScenarioRequest, correction: SiteCorrection):
        self.net = correction.net
        self.scale = correction.scale
        if self.net is not None:
            initial, self.graph = context(req, correction.base)
            with torch.inference_mode():
                self.state = self.net.start(initial).expand(req.samples, -1, -1)

    def step(self, x: Array) -> Array:
        if self.net is None:
            return np.full(x.shape[:-1], np.clip(self.scale, -LIMIT, LIMIT), dtype=float)
        with torch.inference_mode():
            self.state, delta = self.net.step(
                torch.as_tensor(x, dtype=torch.float32), self.graph, self.state
            )
            return (self.scale * delta).clamp(-LIMIT, LIMIT).numpy().astype(float)
