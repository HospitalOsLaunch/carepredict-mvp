"""Shared-weight recurrent state, learned graph vector field and physical observation map."""

from __future__ import annotations

import torch
from torch import Tensor, nn

HISTORY, HOURS, TARGETS = 6, 4, 3
STEPS = HOURS * 2
# queue, occupied and outstanding IDE minutes per unit of bed capacity
UNITS = (1.0, 1.0, 30.0)


class ModelUnavailable(ValueError):
    """Stored model material cannot be used for a new prediction."""


class GraphWorld(nn.Module):
    def __init__(self, *, messages: bool = True, actions: bool = True, width: int = 20):
        super().__init__()
        self.messages = messages
        self.actions = actions
        self.encoder = nn.GRU(8, width, batch_first=True)
        self.message = nn.Linear(width, width)
        self.field = nn.Sequential(nn.Linear(2 * width + 4, 48), nn.Tanh(), nn.Linear(48, width))
        self.readout = nn.Sequential(nn.Linear(width, 32), nn.SiLU(), nn.Linear(32, TARGETS))

    def encode(self, history: Tensor, static: Tensor) -> Tensor:
        # history [batch, time, unit, queue/occupancy/work/new arrivals/past staffing delta].
        batch, length, nodes, _ = history.shape
        features = torch.cat((history, static[:, None].expand(-1, length, -1, -1)), dim=-1)
        _, state = self.encoder(features.transpose(1, 2).reshape(batch * nodes, length, -1))
        latent: Tensor = state[0].reshape(batch, nodes, -1)
        return latent

    def transition(
        self,
        state: Tensor,
        static: Tensor,
        graph: Tensor,
        inherited: Tensor,
        proposed: Tensor,
        delta_hours: Tensor,
    ) -> Tensor:
        # Inbound edges specify which wards can affect this ward. Isolated wards receive zero.
        neighbors = (
            graph @ torch.tanh(self.message(state)) if self.messages else torch.zeros_like(state)
        )
        action = proposed if self.actions else torch.zeros_like(proposed)
        args = torch.cat((state, neighbors, static, (inherited + action).unsqueeze(-1)), -1)
        velocity: Tensor = self.field(args)
        return state + delta_hours.reshape(-1, 1, 1) * velocity

    def observe(self, state: Tensor) -> Tensor:
        raw = self.readout(state)
        return torch.stack(
            (
                nn.functional.softplus(raw[..., 0]),
                raw[..., 1].sigmoid(),
                nn.functional.softplus(raw[..., 2]),
            ),
            dim=-1,
        )

    def forward(
        self,
        history: Tensor,
        static: Tensor,
        graph: Tensor,
        inherited: Tensor,
        proposed: Tensor,
        durations: Tensor,
        boundaries: tuple[int, ...],
    ) -> Tensor:
        state = self.encode(history, static)
        series = []
        for k in range(inherited.shape[1]):
            state = self.transition(
                state, static, graph, inherited[:, k], proposed[:, k], durations[:, k]
            )
            if k in boundaries:
                series.append(self.observe(state))
        return torch.stack(series, dim=1)
