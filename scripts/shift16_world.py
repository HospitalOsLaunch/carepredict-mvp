"""Disjoint chronological synthetic cohorts for recalibration and evaluation.

The outcomes use the same physical meter as MAIN-H4-15, on new sites,
with independent evaluator seeds. Only completed intervals may be exposed
to a decision. The signed pressure strength belongs to the evaluator.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.latent_bed_turnover_data import redate
from scripts.latent_flow_benchmark import make_requests
from scripts.latent_resource_training_data import Plan
from scripts.selection_data import build
from scripts.shift15_world import paired_paths

CAL = range(16100, 16116)
TEST = range(16200, 16224)
SMOKE = 16099
CAL_AT = datetime(2027, 1, 11, 10, tzinfo=UTC)
TEST_AT = datetime(2027, 1, 18, 10, tzinfo=UTC)
SEED_BASE = 16_000_000_000


@lru_cache(maxsize=41)
def _base(site: int) -> ScenarioRequest:
    if site != SMOKE and site not in CAL and site not in TEST:
        raise ValueError("Unknown synthetic site")
    at = TEST_AT if site in TEST else CAL_AT
    for stream in range(1604, 1636):
        for base in make_requests(site, 12, stream, nodes=3):
            if len({s.unit_id for s in base.stays}) != 3:
                continue
            req = build(site, 0, redate(base.model_dump(), at - base.origin.at), None)
            if any(p.moves for p in req.plans):
                return ScenarioRequest.model_validate({**req.model_dump(), "samples": 16})
    raise ValueError(f"No eligible census for site {site}")


def request(site: int) -> ScenarioRequest:
    """First census with all three units represented and a feasible immediate loan."""
    if type(site) is not int:
        raise ValueError("Require integer site")
    return _base(site).model_copy(deep=True)


def amplitude(site: int) -> float:
    return float(np.random.default_rng([site, 1601]).uniform(0.75, 1.55))


def truth(req: ScenarioRequest, site: int, plans: list[Plan], draw: int) -> Array:
    """Return [positive/zero/negative, plan, tick, ward, channel] on one paired tape."""
    if type(site) is not int or req != _base(site):
        raise ValueError("Wrong development origin")
    return paired_paths(req, site, plans, draw, amplitude(site), SEED_BASE)
