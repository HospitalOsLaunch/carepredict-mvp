"""Evaluator tapes are independent of which continuations a planner explores."""

from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import Array
from scripts import shift16_world as w
from scripts.latent_bed_turnover_data import CleaningMeter
from scripts.latent_flow_benchmark import meter
from scripts.latent_regime_data import PeerPressure, incoming
from scripts.latent_resource_training_data import Plan, calendar
from scripts.shift14_plans import menu


def test_chronological_disjoint_sites_and_feasible_origins() -> None:
    calibration = [w.request(site) for site in w.CAL]
    evaluation = [w.request(site) for site in w.TEST]
    assert len(calibration) == 16 and len(evaluation) == 24
    assert max(r.origin.at + timedelta(hours=r.horizon_hours) for r in calibration) < min(
        r.origin.at for r in evaluation
    )
    origins = [*calibration, *evaluation, w.request(w.SMOKE)]
    assert len({r.origin.hospital_id for r in origins}) == len(origins)
    for r in origins:
        assert r.samples == 16 and len({s.unit_id for s in r.stays}) == 3
        assert len(menu(r)) == 32
        assert any(p.moves for p in r.plans)
    assert sum(bool(r.origin.commitments) for r in calibration) == 6
    assert sum(bool(r.origin.commitments) for r in evaluation) == 7


def branches() -> list[Plan]:
    req = w.request(w.SMOKE)
    original = menu(req)[-1]
    assert original.cleaning and original.priority and original.moves
    move = original.moves[0]
    first = move.model_copy(update={"fte": 0.5, "start_min": 30.0, "end_min": 90.0})
    second = move.model_copy(update={"start_min": 120.0, "end_min": 300.0})
    return [
        Plan("no_op"),
        replace(original, name="priorities", moves=()),
        replace(original, name="short", moves=(first,)),
        replace(original, name="twice", moves=(first, second)),
    ]


def test_two_revisions_preserve_realized_prefix_and_order_invariance() -> None:
    req = w.request(w.SMOKE)
    plans = branches()
    paths = w.truth(req, w.SMOKE, plans, 0)
    assert paths.shape == (3, 4, 16, 3, 8)
    np.testing.assert_array_equal(paths[:, 1, :1], paths[:, 2, :1])
    np.testing.assert_array_equal(paths[:, 2, :4], paths[:, 3, :4])
    np.testing.assert_array_equal(
        paths[:, [3, 0, 2]], w.truth(req, w.SMOKE, [plans[i] for i in (3, 0, 2)], 0)
    )
    np.testing.assert_array_equal(paths[:, 3:], w.truth(req, w.SMOKE, [plans[3]], 0))
    np.testing.assert_array_equal(
        paths[..., 3], np.broadcast_to(paths[0, 0, ..., 3], paths[..., 3].shape)
    )
    np.testing.assert_array_equal(paths[0, :, 0], paths[2, :, 0])
    assert not np.array_equal(paths[0], paths[2])
    assert not np.array_equal(paths[..., 3], w.truth(req, w.SMOKE, plans, 1)[..., 3])


def test_two_revisions_match_independent_scalar_meter() -> None:
    req = w.request(w.SMOKE)
    plan = branches()[-1]
    draw = 3
    paths = w.truth(req, w.SMOKE, [plan], draw)
    gain = w.amplitude(w.SMOKE)
    seed = 16_000_000_000 + w.SMOKE * 1_000_000 + draw
    hours = calendar(req, w.SMOKE, 0, draw).dispatch(plan.priority)[0]
    for i, sign in enumerate((1, 0, -1)):
        pressure = PeerPressure(incoming(req))

        def offset(
            beds: Array,
            staff: Array,
            blocked: Array,
            arrivals: Array,
            exits: Array,
            *,
            scale: float = sign * gain,
            lag: PeerPressure = pressure,
        ) -> Array:
            return np.asarray(scale * lag(beds, staff, blocked, arrivals, exits))

        expected = meter(
            req,
            plan.moves,
            seed,
            CleaningMeter(req, plan.cleaning, seed),
            realized_hours=hours,
            admission_offset=offset,
        )[0]
        np.testing.assert_array_equal(paths[i, 0], expected)


def test_unknown_sites_and_modified_origins_are_rejected() -> None:
    req = w.request(w.SMOKE)
    with pytest.raises(ValueError, match="Unknown synthetic"):
        w.request(15113)
    with pytest.raises(ValueError, match="Wrong development"):
        w.truth(req, w.CAL.start, branches(), 0)
    with pytest.raises(ValueError, match="Wrong development"):
        w.truth(req.model_copy(update={"seed": req.seed + 1}), w.SMOKE, branches(), 0)
    with pytest.raises(ValueError, match="integer draw"):
        w.truth(req, w.SMOKE, branches(), True)
