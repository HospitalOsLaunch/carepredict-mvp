"""Offline continuation plans on the original decision clock.

Each branch fixes dispatch and cleaning at origin. A branch may add one
undated, immediately proposed loan at a later review. Its end is clipped at
the physical request horizon. Scoring a shorter prefix does not cancel the
remainder of that loan. Existing dated commitments stay in the request.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_resource_training_data import Plan
from scripts.shift14_plans import menu as immediate


def start(req: ScenarioRequest, plan: Plan) -> int:
    """Decision tick for the sole new loan, or -1 if no new loan is made."""
    if req.origin.lag_minutes != 0:
        raise ValueError("Require an observed census at the decision")
    if not plan.moves:
        return -1
    if len(plan.moves) != 1:
        raise ValueError("At most one new loan is supported")
    move = plan.moves[0]
    if move.start_min % 30 or not 0 <= move.start_min < move.end_min <= 60 * req.horizon_hours:
        raise ValueError("Require a half-hour start and a loan inside the horizon")
    return int(move.start_min // 30)


def root(plans: Sequence[Plan], plan: Plan) -> int:
    """Find the unique continuation with identical initial priorities and no loan."""
    matches = [
        i
        for i, p in enumerate(plans)
        if not p.moves and p.priority == plan.priority and p.cleaning == plan.cleaning
    ]
    if len(matches) != 1:
        raise ValueError("Require one matching branch without a new loan")
    return matches[0]


def menu(req: ScenarioRequest) -> list[Plan]:
    """Preserve the immediate menu verbatim and append feasible later branches."""
    req = ScenarioRequest.model_validate(req.model_dump())
    base = immediate(req)
    if any(p.moves and p.reference_at is not None for p in req.plans):
        raise ValueError("Cannot retime dated nursing proposals")
    for plan in base:
        if start(req, plan) > 0:
            raise ValueError("Loan templates must start at origin")
        root(base, plan)

    result = base.copy()
    names = {p.name for p in base}
    for tick in range(1, req.steps):
        minute = 30 * tick
        for i, plan in enumerate(base):
            if not plan.moves:
                continue
            template = plan.moves[0]
            loan = Move(
                source=template.source,
                target=template.target,
                fte=template.fte,
                start_min=minute,
                end_min=min(60 * req.horizon_hours, minute + template.end_min),
            )
            # The validated source, destination and FTE are unchanged. Shifting
            # the window can conflict with a later commitment or staffing floor.
            try:
                req.check_plan((loan,))
            except ValueError as exc:
                if not any(
                    reason in str(exc)
                    for reason in ("below its declared minimum", "exceed the donor roster")
                ):
                    raise
                continue
            name = f"auto-later-{tick}-{i}"
            if name in names:
                raise ValueError("Duplicate delayed plan name")
            names.add(name)
            result.append(replace(plan, name=name, moves=(loan,)))
    return result
