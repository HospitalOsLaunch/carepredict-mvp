"""Joint action menus for offline, paired H4/H8 comparisons.

Each plan chooses at most one dispatch priority, one cleaning priority, and
one proposed nursing schedule. The simulation resolves their effects together
on the same random tape. No effects are added or replayed independently.
"""

from __future__ import annotations

from itertools import combinations, product

import numpy as np

from hospitalos.latent_world.regime import SCALES
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.intrashift_mixture import Mixture
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan, plans


def _expand(req: ScenarioRequest) -> tuple[list[Plan], dict[str, list[str]]]:
    # Revalidate even a model_copy constructed by an offline caller. Once each
    # family is valid in isolation, combining different families adds no second
    # use of a dispatch priority, a cleaning priority, or a nursing schedule.
    req = ScenarioRequest.model_validate(req.model_dump())
    if (
        req.shared_resources is None
        or req.bed_turnover is None
        or req.shift_plan
        or req.generate_plans
    ):
        raise ValueError("Require fixed shared dispatch and cleaning menus")
    if any(
        p.departure_offer_ids
        or p.moves_at(req.origin.at) != p.moves
        or p.cleaning_at(req.origin.at) != p.cleaning_priority
        or bool(p.moves) == bool(p.cleaning_priority)
        for p in req.plans
    ):
        raise ValueError("Each proposal must specify a single synchronized action family")
    result = plans(req)
    parts = {p.name: [p.name] if i else [] for i, p in enumerate(result)}
    if len(parts) != len(result):
        raise ValueError("Duplicate action names")
    families = (
        [p for p in result if p.priority is not None],
        [p for p in result if p.cleaning is not None],
        [p for p in result if p.moves],
    )
    for size in (2, 3):
        for groups in combinations(families, size):
            for joint in product(*groups):
                # Index in a deterministic menu prevents collisions when input IDs
                # themselves contain separators. The parts map preserves those IDs.
                name = f"auto-joint-{len(result)}"
                if name in parts:
                    raise ValueError("Duplicate combined plan name")
                parts[name] = [p.name for p in joint]
                result.append(
                    Plan(
                        name,
                        next((p.moves for p in joint if p.moves), ()),
                        next((p.cleaning for p in joint if p.cleaning), None),
                        next((p.priority for p in joint if p.priority is not None), None),
                    )
                )
    return result, parts


def menu(req: ScenarioRequest) -> list[Plan]:
    """Keep the entire single-action prefix and append feasible pairs, then triples."""
    return _expand(req)[0]


def actions(req: ScenarioRequest) -> dict[str, list[str]]:
    return _expand(req)[1]


def simulate_menu(req: ScenarioRequest, models: Models) -> dict[str, Array]:
    """Components are physical followed by the six positive linear scales."""
    # Mixture already built the shared random tape and every distinct dispatch
    # allocation from the single plans. Expand its request-local menu before
    # any component is cached. Each component still uses the production solver
    # and conservation checks for every plan.
    mix = Mixture(req, models)
    mix._runner.menu = menu(mix._runner.req)
    mix._runner.names = [p.name for p in mix._runner.menu]
    parts = [mix._component("linear", s) for s in SCALES]
    return {
        **{h: np.stack([c.waits[h] for c in parts]) for h in ("H4", "H8")},
        "means": np.stack([c.means for c in parts]),
    }
