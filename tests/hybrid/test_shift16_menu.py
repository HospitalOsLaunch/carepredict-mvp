from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest

from hospitalos.latent_world.contract import Commitment
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import available_staff
from scripts.latent_resource_training_data import Plan
from scripts.selection_data import observed, probe
from scripts.shift15_menu import menu, root, start
from scripts.shift16_menu import Menu, label, options


@pytest.fixture(scope="module")
def req() -> ScenarioRequest:
    return probe(13100, 4, observed(13100, 0)[:4])


def test_historical_menu_is_a_prefix_at_every_eligible_review(req: ScenarioRequest) -> None:
    old = menu(req)
    m = Menu(req)
    keep = Plan("no_op")
    now = m.options(keep, 0, True)
    assert len(now) == 80
    narrow = m.options(keep, 0, False)
    assert narrow == now[:32] == old[:32]
    assert len({(p.priority, p.cleaning, p.moves) for p in now}) == 80
    assert len({label(p) for p in now}) == len({p.name for p in now}) == 80
    assert label(keep) == "Maintien"
    now.clear()
    assert len(m.options(keep, 0, True)) == 80
    for i, p in enumerate(narrow):
        if p.moves:
            assert m.options(p, 8, False) == [p]
            continue
        for tick in range(1, 16):
            historical = [p, *(q for q in old if start(req, q) == tick and root(old, q) == i)]
            assert m.options(p, tick, False) == historical
            wide = m.options(p, tick, True)
            assert wide[: len(historical)] == historical
            assert len(wide) == len({q.moves for q in wide}) == (5 if tick < 14 else 3)
            for q in wide[1:]:
                assert q.priority == p.priority and q.cleaning == p.cleaning
                assert q.moves[0].start_min == tick * 30
                assert q.moves[0].end_min in {min(480, tick * 30 + d) for d in (60, 180)}
                req.check_plan(q.moves)


def test_second_loan_preserves_priorities_roster_and_elapsed_branch(req: ScenarioRequest) -> None:
    m = Menu(req)
    p = next(
        p for p in m.options(Plan("no_op"), 0, True) if p.priority and p.cleaning and not p.moves
    )
    first = next(
        q
        for q in m.options(p, 3, True)
        if q.moves and q.moves[0].fte == 0.5 and q.moves[0].end_min == 150
    )
    assert "0,5 ETP" in label(first)
    assert m.options(first, 4, True) == [first]
    choices = m.options(first, 5, True)
    assert len(choices) == 5
    for second in choices[1:]:
        assert second.moves[:1] == first.moves and second.moves[-1].start_min == 150
        assert (second.priority, second.cleaning) == (p.priority, p.cleaning)
        req.check_plan(second.moves)
        np.testing.assert_array_equal(
            available_staff(req, second.moves)[:5], available_staff(req, first.moves)[:5]
        )
        assert m.options(second, 14, True) == [second]
        assert options(req, second, 14, True) == [second]


def test_commitment_can_rule_out_full_loan_but_allow_half(req: ScenarioRequest) -> None:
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
    donor = next(w for w in req.origin.wards if w.id == loan.source)
    thresholds[loan.source] = thresholds[loan.source].model_copy(
        update={"minimum_nurses": donor.nurses - 1.5}
    )
    held = req.model_copy(update={"origin": origin, "thresholds": thresholds})
    m = Menu(held)
    p = Plan("no_op")
    assert m.options(p, 6, False) == [p]
    assert [q.moves[0].fte for q in m.options(p, 6, True)[1:]] == [0.5, 0.5]
    assert len(m.options(p, 8, True)) == 5


def test_reject_forged_changed_or_future_commitments(req: ScenarioRequest) -> None:
    m = Menu(req)
    keep = Plan("no_op")
    first = m.options(keep, 1, True)[1]
    with pytest.raises(ValueError, match="future"):
        m.options(first, 1, True)
    with pytest.raises(ValueError, match="Unknown"):
        m.options(replace(first, name="invented"), 2, True)
    with pytest.raises(ValueError, match="matching branch"):
        m.options(replace(first, priority="not-a-ward"), 2, True)
    with pytest.raises(ValueError, match="sequential"):
        m.options(replace(first, moves=first.moves * 2), 2, True)
    with pytest.raises(ValueError, match="maintenance"):
        m.options(first, 0, True)
    with pytest.raises(ValueError, match="tick"):
        m.options(keep, 16, True)


def test_no_loan_invented_without_proposed_direction(req: ScenarioRequest) -> None:
    fixed = req.model_copy(update={"plans": tuple(p for p in req.plans if not p.moves)})
    m = Menu(fixed)
    keep = Plan("no_op")
    assert m.options(keep, 0, True) == m.options(keep, 0, False)
    assert m.options(keep, 8, True) == [keep]
