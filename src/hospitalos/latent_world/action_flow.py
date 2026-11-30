"""Shared recurrent adjustment of admission odds and next nursing workload."""

from __future__ import annotations

from typing import Any

import numpy as np
import torch
from numpy.typing import NDArray
from torch import Tensor, nn

Array = NDArray[np.float64]
WIDTH = 12


class ActionFlow(nn.Module):
    """Seven operational inputs and three graph readouts; identical size in the masked control."""

    def __init__(self) -> None:
        super().__init__()
        self.transition = nn.Linear(10 + WIDTH, WIDTH)
        self.outputs = nn.Linear(WIDTH, 2)
        nn.init.zeros_(self.outputs.weight)
        nn.init.zeros_(self.outputs.bias)

    def forward(
        self, inputs: Tensor, state: Tensor, fraction: float = 1.0
    ) -> tuple[Tensor, Tensor]:
        proposal = self.transition(torch.cat((inputs, state), dim=-1)).tanh()
        updated = state + fraction * (proposal - state)
        correction = self.outputs(updated).tanh()
        return updated, torch.stack((1.5 * correction[..., 0], 0.35 * correction[..., 1]), dim=-1)


class ActionFlowPaths:
    """One hidden state for every Monte Carlo path and ward; no sharing across plans."""

    def __init__(self, checkpoint: dict[str, Any], samples: int, units: int):
        # Loading an evaluated network must not consume the process training RNG.
        # A meta-device module has no random parameter storage before assignment.
        with torch.device("meta"):
            self.model = ActionFlow()
        self.model.load_state_dict(
            {k: torch.tensor(v, dtype=torch.float32) for k, v in checkpoint.items()}, assign=True
        )
        self.model.eval()
        self.state = torch.zeros(samples, units, WIDTH)

    def step(
        self,
        queue: Array,
        occupied: Array,
        work: Array,
        staff: Array,
        blocked: Array | int,
        inflow: Array,
        exits: Array,
        beds: Array,
        graph: Array,
        fraction: float,
    ) -> tuple[Array, Array]:
        features = np.stack(
            np.broadcast_arrays(
                queue / beds,
                occupied / beds,
                work / (30 * beds),
                staff * 4 / beds,
                blocked / beds,
                inflow / (fraction * beds),
                exits / (fraction * beds),
                graph[:, 0] / beds,
                graph[:, 1] / beds,
                graph[:, 2] / (30 * beds),
            ),
            axis=-1,
        )
        with torch.inference_mode():
            self.state, delta = self.model(
                torch.as_tensor(features, dtype=torch.float32), self.state, fraction
            )
        return delta[..., 0].numpy().astype(float), delta[..., 1].numpy().astype(float)
