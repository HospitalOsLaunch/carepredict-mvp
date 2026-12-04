"""A continuation can add a feasible loan without rewriting the first decision."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest

from hospitalos.latent_world.contract import Commitment
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import available_staff
from scripts.selection_data import observed, probe
from scripts.shift14_plans import menu as immediate
from scripts.shift15_menu import menu, root, start


@pytest.fixture(scope="module")
def req() -> ScenarioRequest:
    return probe(13100, 4, observed(13100, 0)[:4])


def test_all_reviews_keep_priorities_and_historical_prefix(req: ScenarioRequest) -> None:
    before = req.model_dump_json()
    base = immediate(req)
    expanded = menu(req)
    assert expanded[: len(base)] == base
    assert expanded == menu(req)
    assert len(expanded) == len({p.name for p in expanded}) == 272
    branches = {i for i, p in enumerate(expanded) if not p.moves}
    assert len(branches) == 16
    assert {(root(expanded, p), start(req, p)) for p in expanded} == {
        (i, t) for i in branches for t in range(-1, 16)
    }
    assert req.origin.decision_commitments(480)
    baseline = available_staff(req, ())
    for plan in expanded:
        anchor = expanded[root(expanded, plan)]
        assert not anchor.moves
        assert (anchor.cleaning, anchor.priority) == (plan.cleaning, plan.priority)
        if not plan.moves:
            continue
        req.check_plan(plan.moves)
        tick = start(req, plan)
        loan = plan.moves[0]
        assert loan.end_min == min(480, 30 * tick + 180)
        expected = baseline.copy()
        for i, ward in enumerate(req.origin.wards):
            expected[tick : tick + 6, i] += int(ward.id == loan.target) - int(
                ward.id == loan.source
            )
        np.testing.assert_allclose(available_staff(req, plan.moves), expected)
    assert req.model_dump_json() == before


def test_future_commitment_excludes_only_overlapping_delays(req: ScenarioRequest) -> None:
    # This appointment is anchored to the earlier snapshot. Its actual window
    # is [180, 240), exactly abutting both admissible boundary starts.
    loan = req.plans[-1].moves[0]
    later = Commitment(
        source=loan.source,
        target=loan.target,
        start_min=240,
        end_min=300,
        fte=1,
        commitment_id="later",
        available_at=req.origin.at,
        reference_at=req.origin.at - timedelta(hours=1),
    )
    origin = req.origin.model_copy(update={"commitments": (*req.origin.commitments, later)})
    thresholds = dict(req.thresholds)
    thresholds[loan.source] = thresholds[loan.source].model_copy(update={"minimum_nurses": 2.8})
    held = req.model_copy(update={"origin": origin, "thresholds": thresholds})
    choices = menu(held)
    assert {start(held, p) for p in choices} == {-1, 0, *range(8, 16)}
    assert len(choices) == 16 * 10
    for p in choices:
        held.check_plan(p.moves)


def test_no_invented_loan_or_retimed_appointment(req: ScenarioRequest) -> None:
    fixed = req.model_copy(update={"plans": req.plans[:-1]})
    assert menu(fixed) == immediate(fixed)
    nurse = req.plans[-1]
    dated = nurse.model_copy(update={"reference_at": req.origin.at})
    with pytest.raises(ValueError, match="dated nursing"):
        menu(req.model_copy(update={"plans": (*req.plans[:-1], dated)}))
    delayed = nurse.moves[0].model_copy(update={"start_min": 30})
    with pytest.raises(ValueError, match="start at origin"):
        menu(req.model_copy(update={"plans": (nurse.model_copy(update={"moves": (delayed,)}),)}))


def test_reject_ambiguous_branches_and_invalid_clocks(req: ScenarioRequest) -> None:
    baseline = immediate(req)[0]
    for choices in ([], [baseline, baseline]):
        with pytest.raises(ValueError, match="one matching"):
            root(choices, baseline)
    move = req.plans[-1].moves[0]
    with pytest.raises(ValueError, match="one new loan"):
        start(req, replace(baseline, moves=(move, move)))
    off_grid = move.model_copy(update={"start_min": 5})
    with pytest.raises(ValueError, match="half-hour"):
        start(req, replace(baseline, moves=(off_grid,)))
    late = req.origin.model_copy(update={"at": req.origin.at + timedelta(minutes=5)})
    with pytest.raises(ValueError, match="observed census"):
        start(req.model_copy(update={"origin": late}), baseline)
