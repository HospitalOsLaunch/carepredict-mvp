"""Main-engine adapter for the staffing-only sequential development environment.

Only an Origin and admissible actions cross the evaluator boundary. The ward
environment has aggregate censuses, not individual stays: the adapter declares a
fixed synthetic age proxy for existing occupants. Its limitations are deliberate
and reported; it never reads the environment's hidden state, law or future tape.
All probabilistic paths use main's conservative physical simulator and readouts.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import numpy as np
import torch
from numpy.typing import NDArray

from hospitalos.latent_world.contract import Move, Origin
from hospitalos.latent_world.learning import load_net, model_payload
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import Bulletin, ScenarioRequest, Stay, Thresholds
from hospitalos.latent_world.scenarios import (
    check_coefficients,
    common_tape,
    simulate,
    validate_scenario_heads,
    wait_by_unit,
)
from hospitalos.latent_world.sequential_risk import content_hash

Array = NDArray[np.float64]
VERSION = "MAIN-H4-19/main-staffing-adapter-v1"
LOSS_MINUTES = 60.0
RISK_TOLERANCE = 0.2
SUCCESS_MINIMUM = 0.65


def graph_hash(net: GraphWorld) -> str:
    h = hashlib.sha256()
    h.update(content_hash({"messages": net.messages, "actions": net.actions}).encode())
    for key, tensor in sorted(net.state_dict().items()):
        h.update(content_hash([key, str(tensor.dtype), list(tensor.shape)]).encode())
        h.update(tensor.detach().cpu().contiguous().numpy().tobytes())
    return h.hexdigest()


def seed_for(*parts: object) -> int:
    return int(content_hash(list(parts))[:16], 16) % (2**31)


def staffing_menu(origin: Origin, maximum: int = 9) -> tuple[tuple[Move, ...], ...]:
    """Public roster/commitments only; rotate doses after covering all graph edges."""
    if type(maximum) is not int or not 2 <= maximum <= 40:
        raise ValueError("Invalid bounded action menu")
    options: list[tuple[Move, ...]] = [()]
    for phase in range(2):
        for i, edge in enumerate(origin.edges):
            fte, duration = ((0.25, 60.0), (0.5, 120.0))[(phase + i) % 2]
            action = (
                Move(
                    source=edge.source, target=edge.target, start_min=0.0, end_min=duration, fte=fte
                ),
            )
            try:
                origin.check_moves(origin.decision_commitments(480.0) + action)
            except ValueError:
                continue
            options.append(action)
            if len(options) == maximum:
                return tuple(options)
    return tuple(options)


def request(
    origin: Origin,
    *,
    samples: int,
    seed: int,
    readout: Literal["full_state", "no_latent"] = "full_state",
) -> ScenarioRequest:
    context = {
        w.id: Bulletin(
            issued_at=origin.at,
            source="sequential-neutral-bulletin",
            programmed_activity=(0.0,) * 8,
            weather_anomaly=(0.0,) * 8,
            gathering_activity=(0.0,) * 8,
        )
        for w in origin.wards
    }
    stays = tuple(
        Stay(
            id=f"snapshot-{w.id}-{i}",
            unit_id=w.id,
            admitted_at=origin.observed_at - timedelta(hours=4 + i % 5),
            available_at=origin.at,
            planned=False,
            complex_discharge_at_admission=False,
        )
        for w in origin.wards
        for i in range(int(origin.history[-1].wards[w.id].occupied))
    )
    return ScenarioRequest(
        origin=origin,
        context=context,
        stays=stays,
        thresholds={
            w.id: Thresholds(
                minimum_nurses=0.0,
                queue_patients=10,
                occupied_fraction=0.95,
                outstanding_nursing_minutes=60.0,
                max_added_wait_patient_minutes=LOSS_MINUTES,
                max_wait_exceedance_probability=RISK_TOLERANCE,
            )
            for w in origin.wards
        },
        generate_plans=False,
        samples=samples,
        seed=seed,
        flow_readout=readout,
    )


@dataclass(frozen=True)
class Forecasts:
    costs: Array  # option, independent future, unit; common tape between options
    selected_index: int
    gain: float
    success_probability: float
    loss_probability: float
    samples: int
    seed: int

    @property
    def eligible(self) -> bool:
        return (
            self.selected_index > 0
            and self.gain > 0
            and self.success_probability >= SUCCESS_MINIMUM
            and self.loss_probability <= RISK_TOLERANCE
        )


class MainPredictor:
    """Frozen GraphWorld plus its refitted readouts, without evaluator privileges."""

    def __init__(
        self,
        net: GraphWorld,
        weights: dict[str, Any],
        *,
        readout: Literal["full_state", "no_latent"] = "full_state",
    ):
        self.net = copy.deepcopy(net).eval()
        self.weights = copy.deepcopy(weights)
        check_coefficients(self.weights)
        self.readout = readout
        self.model_hash = self._fingerprint()

    def _fingerprint(self) -> str:
        return content_hash(
            {
                "graph": graph_hash(self.net),
                "heads": self.weights,
                "readout": self.readout,
                "adapter": VERSION,
            }
        )

    @torch.inference_mode()
    def forecast(
        self,
        origin: Origin,
        options: tuple[tuple[Move, ...], ...],
        *,
        samples: int,
        seed: int,
    ) -> Forecasts:
        if not options or options[0] != ():
            raise ValueError("The first option must continue all inherited commitments")
        if self.model_hash != self._fingerprint():
            raise ValueError("Frozen forecasting artifacts were mutated")
        req = request(origin, samples=samples, seed=seed, readout=self.readout)
        validate_scenario_heads(req, self.weights)
        tape = common_tape(req, self.weights)
        values = []
        for action in options:
            req.check_plan(action)
            path = simulate(req, self.net, action, self.weights, tape)
            if not np.isfinite(path).all() or (path < 0).any():
                raise ValueError("The main physical simulator returned an invalid state")
            canonical_ids = [w.id for w in req.origin.wards]
            order = [canonical_ids.index(w.id) for w in origin.wards]
            values.append(wait_by_unit(req, path)[:, order])
        costs = np.stack(values)
        if len(options) == 1:
            return Forecasts(costs, 0, 0.0, 0.0, 0.0, samples, seed)
        delta = costs[1:] - costs[:1]
        total = delta.sum(-1)
        loss = delta.max(-1) > LOSS_MINUTES
        gains = -total.mean(-1)
        success = ((total < 0) & ~loss).mean(-1)
        risks = loss.mean(-1)
        eligible = (gains > 0) & (success >= SUCCESS_MINIMUM) & (risks <= RISK_TOLERANCE)
        chosen = int(np.argmax(np.where(eligible, gains, -np.inf) if eligible.any() else gains))
        return Forecasts(
            costs,
            chosen + 1,
            float(gains[chosen]),
            float(success[chosen]),
            float(risks[chosen]),
            samples,
            seed,
        )


def refit_readouts(net: GraphWorld) -> dict[str, Any]:
    """Refit every graph-dependent head used here on its original development sites."""
    from scripts.latent_bed_turnover_data import fit_turnover_heads
    from scripts.latent_flow_benchmark import fit_calibrated_heads

    weights = fit_calibrated_heads(net)
    weights["turnover_readouts"] = fit_turnover_heads(net)
    return weights


def load_reference(checkpoint: Path, heads: Path) -> MainPredictor:
    net = load_net(model_payload(checkpoint.read_bytes())["weights"])
    return MainPredictor(net, json.loads(heads.read_text()))


def wait_cost(origin: Origin, path: Array) -> Array:
    """Actual trajectory's trapezoidal patient-minutes by unit, including its origin."""
    if path.ndim != 3 or path.shape[1:] != (len(origin.wards), 3) or not len(path):
        raise ValueError("Expected a nonempty realized ward trajectory")
    if not np.isfinite(path).all() or (path < 0).any():
        raise ValueError("Realized physical states must be finite and nonnegative")
    q0 = np.asarray([origin.history[-1].wards[w.id].waiting for w in origin.wards])
    return np.asarray(30 * path[..., 0].sum(0) + 15 * (q0 - path[-1, :, 0]))
