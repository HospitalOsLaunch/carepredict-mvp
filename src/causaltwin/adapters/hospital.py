"""The hospital twin (`hospitalos.twin`) as one domain of the causal twin platform.

`HospitalSimulator` implements the `Simulator` contract over `DigitalTwin`. The generic
exports (SDPO hints, robust preferences, trajectories) then apply to the hospital bench
unchanged. Each step is one hour, and the continuation is usual practice unless another
policy is given. Effect variants come from the declared prior of bench v2
(`sample_effects`).
"""

from __future__ import annotations

import tempfile
from dataclasses import replace
from pathlib import Path

import numpy as np

from hospitalos.twin.augment import parametric_episode
from hospitalos.twin.calibrate import calibrate, hosting_delay_quantiles, to_records
from hospitalos.twin.contract import load_export
from hospitalos.twin.demo_export import generate
from hospitalos.twin.env import (
    DigitalTwin,
    Policy,
    TwinConfig,
    TwinState,
    sample_effects,
    usual_practice,
)


class HospitalSimulator:
    def __init__(
        self, twin: DigitalTwin, continuation: Policy = usual_practice, name: str = "hospital"
    ) -> None:
        self.twin = twin
        self.continuation = continuation
        self.name = name

    def reset(self, seed: int) -> TwinState:
        """Decision start of the episode (fixed episode: the seed does not change it)."""
        return self.twin.reset()

    def legal_actions(self, state: TwinState) -> list[int]:
        return [int(a) for a in np.flatnonzero(self.twin.mask(state))]

    def action_label(self, action: int) -> str:
        decoded = self.twin.decode(action)
        if decoded is None:
            return "aucune_action"
        kind, unit = decoded
        return f"{kind}(unite={unit})"

    def step(self, state: TwinState, action: int) -> float:
        return self.twin.step(state, action)

    def clone(self, state: TwinState) -> TwinState:
        return state.clone()

    def done(self, state: TwinState) -> bool:
        return self.twin.done(state)

    def default_action(self, state: TwinState) -> int:
        return self.continuation(state)

    def render(self, state: TwinState) -> str:
        twin = self.twin
        lines = [
            "Domain: hospital bed management (synthetic stand-in)",
            f"Hour {state.t} (day {state.t // 24}, {state.t % 24:02d}:00)",
            f"Queue waiting for a bed: {len(state.queue)} patients",
            f"Downstream expedites left today: {state.budget}; downstream requests left: "
            f"{state.request_budget}; surge beds open: {len(state.surge)}",
            "Units (free beds / patients / medically cleared):",
        ]
        for u in range(twin.U):
            cleared = sum(1 for p in state.units[u] if p.cleared_h is not None)
            lines.append(
                f"- unit {u}: {twin.free_beds(state, u)} / {len(state.units[u])} / {cleared}"
            )
        lines.append(
            "Possible actions: "
            + ", ".join(self.action_label(a) for a in self.legal_actions(state))
        )
        lines.append("Objective: minimize waiting, outlier stays, cancellations and surge use")
        return "\n".join(lines)

    def variants(self, k: int, rng: np.random.Generator) -> list[HospitalSimulator]:
        """The nominal simulator then k draws of the declared effect prior (same episode,
        compatible states)."""
        sims = [self]
        for _ in range(k):
            config = sample_effects(rng, self.twin.config)
            sims.append(
                HospitalSimulator(
                    DigitalTwin(self.twin.episode, config), self.continuation, self.name
                )
            )
        return sims


def demo_simulator(weeks: int = 6, seed: int = 3, decision_weeks: int = 1) -> HospitalSimulator:
    """A simulator on the synthetic stand-in export (aggregates-only episode)."""
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        generate(directory, weeks=weeks, seed=seed)
        export = load_export(directory / "sejours.csv", directory / "capacite.csv")
    records = to_records(export)
    calibration = calibrate(records)
    episode = parametric_episode(
        calibration, np.random.default_rng(seed), weeks=decision_weeks, warmup_weeks=1
    )
    config = replace(TwinConfig(), hosting_delay_quantiles=hosting_delay_quantiles(records))
    return HospitalSimulator(DigitalTwin(episode, config))
