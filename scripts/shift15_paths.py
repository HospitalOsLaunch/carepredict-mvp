"""Paired H8 forecast trees for the offline half-hour replanning experiment.

A regime fixes the sign of the frozen linear admission correction for the
whole path. Its state still responds to admissions and staffing on that path.
The negative scale is a stress hypothesis, never an adapted site parameter.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, simulate
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.regime_replay import Replay
from scripts.shift15_menu import menu, root

SIGNS = (1.0, 0.0, -1.0)


def check_prefix(plans: list[Plan], paths: Array) -> None:
    """Reject anticipatory effects in [..., plan, tick, ward, channel] paths."""
    if paths.ndim < 4 or paths.shape[-4] != len(plans):
        raise ValueError("Expected one path per plan")
    for j, p in enumerate(plans):
        if not p.moves:
            continue
        i = root(plans, p)
        tick = int(min(m.start_min for m in p.moves) // 30)
        if not np.array_equal(paths[..., j, :tick, :, :], paths[..., i, :tick, :, :]):
            raise ValueError("A future staffing change altered its observed prefix")


def forecast(req: ScenarioRequest, models: Models, plans: list[Plan]) -> Array:
    """Return [sign (+, 0, −), draw, plan, half-hour, ward, channel].

    Replay selects the same physical readout as MAIN-H4-14. This excludes
    future neural stock predictions from admission and workload transitions.
    A common tape and fixed dispatch allocations couple every alternative.
    """
    if not plans or plans[0] != Plan("no_op") or len({p.name for p in plans}) != len(plans):
        raise ValueError("Require distinct plan names and maintenance first")
    allowed = {p.name: p for p in menu(req)}
    for p in plans:
        if allowed.get(p.name) != p:
            raise ValueError("Require a proposed feasible branch")
        if p.moves:
            root(plans, p)
    runner = Replay(req, models.physical())
    req = runner.req

    policy = models.policy(req, "linear", 1.0, "shift15")
    correction = policy.correction
    if correction is None or correction.net is None or correction.net.kind != "linear":
        raise ValueError("Require the frozen linear admission correction")
    result = np.empty((len(SIGNS), req.samples, len(plans), req.steps, len(req.origin.wards), 8))
    for s, scale in enumerate(SIGNS):
        # SiteCorrection validates signed scales and applies the scale to
        # each bounded logit adjustment before sampling the next admission.
        current = replace(correction, scale=scale) if scale else None
        for j, p in enumerate(plans):
            path = simulate(
                req,
                policy.base,
                p.moves,
                policy.weights,
                runner.tape,
                p.cleaning,
                allocation=runner.allocations[p.priority],
                correction=current,
            )
            check_conservation(req, path)
            result[s, :, j] = path.swapaxes(0, 1)
    check_prefix(plans, result)
    return result
