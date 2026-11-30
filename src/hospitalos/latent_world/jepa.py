"""Experimental two-scale H4 joint-embedding predictor for the cockpit scenario engine."""

from __future__ import annotations

from copy import deepcopy

import torch
from torch import Tensor, nn
from torch.nn import functional as F

from .model import TARGETS, GraphWorld


class HierarchicalWorld(GraphWorld):
    """Ward dynamics coupled to one permutation-invariant network state.

    Only the training loss can see future observations. The scenario engine calls forward with
    the same public history, graph, allocations and time cuts as the frozen cockpit model.
    """

    def __init__(self, *, messages: bool = True, commitments: bool = True, width: int = 20):
        super().__init__(messages=messages, width=width)
        self.commitments = commitments
        self.observation = nn.Sequential(nn.Linear(TARGETS, width), nn.Tanh())
        self.aggregate = nn.Sequential(nn.Linear(width, width), nn.Tanh())
        self.pool_input = nn.Sequential(nn.Linear(width + 4, width), nn.Tanh())
        self.network_field = nn.Sequential(
            nn.Linear(2 * width, width), nn.Tanh(), nn.Linear(width, width)
        )
        self.feedback = nn.Linear(width, width, bias=False)
        self.target_observation = deepcopy(self.observation).requires_grad_(False)
        self.target_aggregate = deepcopy(self.aggregate).requires_grad_(False)

    def representations(
        self,
        history: Tensor,
        static: Tensor,
        graph: Tensor,
        inherited: Tensor,
        proposed: Tensor,
        durations: Tensor,
        boundaries: tuple[int, ...],
    ) -> tuple[Tensor, Tensor]:
        local = self.encode(history, static) + self.observation(history[:, -1, :, :TARGETS])
        network = self.aggregate(local.mean(1))
        inherited = inherited if self.commitments else torch.zeros_like(inherited)
        ward_series, network_series = [], []
        for step in range(durations.shape[1]):
            delta = durations[:, step]
            allocation = inherited[:, step] + proposed[:, step]
            ward_inputs = torch.cat((local, static, allocation.unsqueeze(-1)), -1)
            pooled = self.pool_input(ward_inputs).mean(1)
            network = network + delta[:, None] * self.network_field(
                torch.cat((network, pooled), -1)
            )
            local = self.transition(
                local, static, graph, inherited[:, step], proposed[:, step], delta
            )
            if self.messages:
                local = local + delta[:, None, None] * self.feedback(network)[:, None]
            if step in boundaries:
                ward_series.append(local)
                network_series.append(network)
        return torch.stack(ward_series, 1), torch.stack(network_series, 1)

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
        local, _ = self.representations(
            history, static, graph, inherited, proposed, durations, boundaries
        )
        return self.observe(local)

    def objective(
        self, inputs: tuple[Tensor, ...], future: Tensor, bounds: tuple[int, ...]
    ) -> Tensor:
        history, static, graph, inherited, proposed, durations = inputs
        local, network = self.representations(
            history, static, graph, inherited, proposed, durations, bounds
        )
        with torch.no_grad():
            target = self.target_observation(future)
            # Each slow target summarizes the two half-hours ending at the hourly boundary.
            hourly = target.unflatten(1, (-1, 2)).mean((2, 3))
            network_target = self.target_aggregate(hourly)
        residual = (self.observe(local) - future) * future.new_tensor([1.0, 1.4, 2.5])
        joint = F.smooth_l1_loss(local, target) + F.smooth_l1_loss(network[:, 1::2], network_target)
        # Keep the online embedding informative across the observed wards in this training batch.
        encoded = self.observation(inputs[0][:, -1, :, :TARGETS]).flatten(0, 1)
        spread = (0.12 - (encoded.var(0, unbiased=False) + 1e-5).sqrt()).clamp_min(0).mean()
        loss: Tensor = residual.square().mean() + 0.15 * joint + 0.05 * spread
        return loss

    @torch.no_grad()
    def update_targets(self) -> None:
        for target, online in (
            (self.target_observation, self.observation),
            (self.target_aggregate, self.aggregate),
        ):
            for frozen, trained in zip(target.parameters(), online.parameters(), strict=True):
                frozen.lerp_(trained, 0.01)
