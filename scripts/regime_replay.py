"""Paired H4/H8 development comparisons on one fixed H8 request.

Reuse the physical draws and dispatch across local calibrations. This is
offline ranking only. A Pareto point can still require review by a ward.
"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import Any

import numpy as np
from torch import nn

from hospitalos.latent_world.admission_residual import fingerprint
from hospitalos.latent_world.regime import frontier as frontier
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    common_tape,
    simulate,
    unit_wait_effects,
    validate_scenario_heads,
    wait_by_unit,
)
from scripts.evaluate_latent_residual import rank
from scripts.evaluate_latent_resource_graph import ordered, prefix, short
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_residual_fit import Policy
from scripts.latent_resource_training_data import plans

Forecast = dict[str, dict[str, Any]]
Key = tuple[str, float]


def digest(model: nn.Module) -> str:
    # Models may be reused or reloaded. Hash their current parameters so an
    # in-place update never inherits forecasts made with the old weights.
    h = hashlib.sha256()
    for name, value in model.state_dict().items():
        h.update(repr((name, value.shape, value.dtype)).encode())
        h.update(value.detach().cpu().numpy().tobytes())
    return h.hexdigest()


def flags(req: ScenarioRequest, waits: Array) -> list[bool]:
    # [draw, plan, ward]. Assess the risk of exceeding each ward's declared
    # limit on paired differences, not on the mean path alone.
    return [
        any(v["requires_review"] for v in unit_wait_effects(req, delta).values())
        for delta in (waits - waits[:, :1]).swapaxes(0, 1)
    ]


class Replay:
    """Request-local cache. No history, weights or sampled paths cross sites."""

    def __init__(self, req: ScenarioRequest, physical: Policy):
        self.req = ScenarioRequest.model_validate({**req.model_dump(), "flow_readout": "no_latent"})
        req = self.req
        if (
            physical.correction is not None
            or req.horizon_hours != 8
            or req.origin.lag_minutes
            or not req.shared_resources
            or not req.bed_turnover
            or req.shift_plan
            or req.generate_plans
            or any(
                p.departure_offer_ids
                or p.moves_at(req.origin.at) != p.moves
                or p.cleaning_at(req.origin.at) != p.cleaning_priority
                for p in req.plans
            )
        ):
            raise ValueError("Require a physical baseline and a fixed synchronized H8 shared menu")
        self.horizons = {"H4": short(req), "H8": req}
        self.physical = physical
        validate_scenario_heads(req, physical.weights)
        self.base_hash = digest(physical.base)
        self.heads_hash = fingerprint(physical.weights)
        self.menu = plans(req)
        self.names = [p.name for p in self.menu]
        self.tape = common_tape(req, physical.weights)
        # Staffing and cleaning never change the allocation calendar.
        self.allocations = {
            priority: self.tape.census.dispatch(req, (), priority)
            for priority in dict.fromkeys(p.priority for p in self.menu)
        }
        self.cache: dict[Key, tuple[Forecast, Array]] = {}
        self.control_cache: tuple[bytes, dict[str, Array]] | None = None

    def _key(self, policy: Policy) -> Key:
        if (
            policy.base is not self.physical.base
            or digest(policy.base) != self.base_hash
            or fingerprint(policy.weights) != self.heads_hash
        ):
            raise ValueError("Replay requires the original physical model and coefficients")
        correction = policy.correction
        if correction is None:
            return ("constant", 0.0)
        # Check provenance and decision time even for zero and repeated scales.
        correction.validate(self.req, policy.base, policy.weights)
        net = correction.net
        if net is None or policy.scale == 0:
            return ("constant", policy.scale)
        return (net.kind + digest(net), policy.scale)

    def forecast(self, policy: Policy) -> Forecast:
        key = self._key(policy)
        if key not in self.cache:
            paths = []
            for plan in self.menu:
                path = simulate(
                    self.req,
                    policy.base,
                    plan.moves,
                    policy.weights,
                    self.tape,
                    plan.cleaning,
                    allocation=self.allocations[plan.priority],
                    correction=policy.correction,
                )
                check_conservation(self.req, path)
                paths.append(path)
            result: Forecast = {}
            for horizon, req in self.horizons.items():
                waits = np.stack([wait_by_unit(req, p[: req.steps]) for p in paths], axis=1)
                costs = waits.mean(0)
                result[horizon] = {
                    "plans": self.names,
                    "unit_ids": [w.id for w in req.origin.wards],
                    "predicted_by_unit": costs.tolist(),
                    "flagged": flags(req, waits),
                    "predicted_worst_unit_change": (costs - costs[0]).max(1).tolist(),
                    "pareto": frontier(self.names, costs),
                    "fallback": "no_op",
                }
            self.cache[key] = (result, np.stack([p.mean(1) for p in paths]))
        return deepcopy(self.cache[key][0])

    def _controls(self, truth: Array) -> dict[str, Array]:
        expected = (len(self.menu), self.req.steps, len(self.req.origin.wards), 8)
        if truth.shape[1:] != expected or len(truth) < 2 or len(truth) % 2:
            raise ValueError("Require two equal draw halves with the same H8 menu and wards")
        key = hashlib.sha256(np.asarray(truth, dtype=np.float64).tobytes()).digest()
        if self.control_cache is None or self.control_cache[0] != key:
            paths = truth.transpose(1, 2, 0, 3, 4)
            for p in paths:
                check_conservation(self.req, p)
            self.control_cache = (
                key,
                {
                    h: np.stack([wait_by_unit(req, p[: req.steps]) for p in paths], axis=1)
                    for h, req in self.horizons.items()
                },
            )
        return self.control_cache[1]

    def score(self, forecast: Forecast, truth: Array) -> Forecast:
        controls = self._controls(truth)
        result: Forecast = {}
        for horizon, req in self.horizons.items():
            f = forecast[horizon]
            costs = np.asarray(f["predicted_by_unit"])
            if (
                f["plans"] != self.names
                or f["unit_ids"] != [w.id for w in req.origin.wards]
                or f["pareto"] != frontier(self.names, costs)
                or f["fallback"] != "no_op"
            ):
                raise ValueError("Mismatched forecast menu, wards or frontier")
            actual = controls[horizon]
            observed = actual.mean(0)
            result[horizon] = {
                **deepcopy(f),
                **rank(req, list(self.names), costs, actual, list(f["flagged"])),
                "control_worst_unit_change": (observed - observed[0]).max(1).tolist(),
                "control_flagged": flags(req, actual),
            }
        return result

    def verify(self, policy: Policy) -> None:
        """Compare both horizons with separate calls through the full engine."""
        forecast = self.forecast(policy)
        means = self.cache[self._key(policy)][1]
        full = {h: policy.replay(req) for h, req in self.horizons.items()}
        prefix(self.req, full["H4"], full["H8"])
        shared = self.allocations[None]
        assert shared is not None
        for plan, row in zip(self.menu, ordered(self.req, full["H8"]), strict=True):
            allocation = self.allocations[plan.priority]
            if (
                allocation is None
                or allocation.report(self.req, shared, plan.priority) != row["dispatch"]
            ):
                raise ValueError("Cached dispatch differs from the full engine")
        for horizon, req in self.horizons.items():
            replay = full[horizon]
            baseline = self.physical.replay(req)
            rows = ordered(req, replay)
            np.testing.assert_allclose(
                [r["mean"] for r in rows], means[:, : req.steps], rtol=1e-6, atol=1e-6
            )
            np.testing.assert_allclose(
                [wait_by_unit(req, np.asarray(r["mean"])) for r in rows],
                forecast[horizon]["predicted_by_unit"],
                rtol=1e-6,
                atol=1e-6,
            )
            if [r["requires_unit_review"] for r in rows] != forecast[horizon]["flagged"]:
                raise ValueError("Review flags differ from the full engine")
            if replay["stays"] != baseline["stays"] or any(
                a["dispatch"] != b["dispatch"] or a["stay_overrides"] != b["stay_overrides"]
                for a, b in zip(rows, ordered(req, baseline), strict=True)
            ):
                raise ValueError("Correction changed dispatch or individual stay predictions")
