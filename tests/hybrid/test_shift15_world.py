"""Paired controls retain all physical history through a staffing revision."""

from dataclasses import replace

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import Array
from scripts import shift15_world as w
from scripts.latent_bed_turnover_data import CleaningMeter
from scripts.latent_flow_benchmark import meter
from scripts.latent_regime_data import PeerPressure, incoming
from scripts.latent_resource_training_data import Plan, calendar
from scripts.shift14_plans import menu


def test_panel_preserves_inherited_loans_and_excludes_smoke() -> None:
    assert len(w.SITES) == 24 and w.SMOKE not in w.SITES
    origins = [w.request(site) for site in w.SITES]
    assert sum(bool(r.origin.commitments) for r in origins) == 8
    assert all(r.origin.at == w.AT and len(menu(r)) == 32 for r in origins)
    assert len({r.origin.hospital_id for r in origins}) == len(origins)


def _branches() -> list[Plan]:
    choices = menu(w.request(w.SMOKE))
    p = choices[-1]
    assert p.moves and p.cleaning and p.priority
    return [
        choices[0],
        replace(p, name="stay", moves=()),
        p,
        *(
            replace(
                p,
                name=f"start-{t}",
                moves=(
                    p.moves[0].model_copy(
                        update={"start_min": 30.0 * t, "end_min": min(480.0, 30.0 * t + 180)}
                    ),
                ),
            )
            for t in (2, 7, 15)
        ),
    ]


def test_revisions_never_change_the_past_or_the_arrival_tape() -> None:
    r = w.request(w.SMOKE)
    plans = _branches()
    paths = w.truth(r, w.SMOKE, plans, 0)
    assert paths.shape == (3, len(plans), 16, 3, 8)
    for regime in paths[1:]:
        np.testing.assert_array_equal(regime[:, 0], paths[0, :, 0])
    assert not np.array_equal(paths[0], paths[2])
    np.testing.assert_array_equal(
        paths[..., 3], np.broadcast_to(paths[0, 0, ..., 3], paths[..., 3].shape)
    )
    for j, t in enumerate((2, 7, 15), 3):
        np.testing.assert_array_equal(paths[:, j, :t], paths[:, 1, :t])
    np.testing.assert_array_equal(
        w.truth(w.request(w.SMOKE, 64), w.SMOKE, plans[::-1], 0), paths[:, ::-1]
    )
    np.testing.assert_array_equal(w.truth(r, w.SMOKE, [plans[-1]], 0), paths[:, -1:])
    assert not np.array_equal(w.truth(r, w.SMOKE, plans, 1)[..., 3], paths[..., 3])


def _scalar(plan: Plan, gain: float, draw: int) -> Array:
    # The original single-path meter advances its own queue, cohort ages,
    # graph pressure and staffing clock without grouping common prefixes.
    req = w.request(w.SMOKE)
    pressure = PeerPressure(incoming(req))

    def offset(beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array) -> Array:
        return np.asarray(gain * pressure(beds, staff, blocked, arrivals, exits))

    seed = 15_000_000_000 + w.SMOKE * 1_000_000 + draw
    clock = calendar(req, w.SMOKE, 0, draw)
    return meter(
        req,
        plan.moves,
        seed,
        CleaningMeter(req, plan.cleaning, seed),
        realized_hours=clock.dispatch(plan.priority)[0],
        admission_offset=offset,
    )[0]


def test_grouped_queues_reproduce_independent_scalar_paths() -> None:
    plans = _branches()
    paths = w.truth(w.request(w.SMOKE), w.SMOKE, plans, 3)
    a = w.amplitude(w.SMOKE)
    for i, gain in enumerate((a, 0.0, -a)):
        for j, p in enumerate(plans):
            np.testing.assert_array_equal(paths[i, j], _scalar(p, gain, 3))


def test_reject_cross_site_inputs_invalid_draw_and_infeasible_move() -> None:
    req = w.request(w.SMOKE)
    plans = _branches()
    with pytest.raises(ValueError, match="Wrong development origin"):
        w.truth(req, w.SITES.start, plans, 0)
    with pytest.raises(ValueError, match="integer draw"):
        w.truth(req, w.SMOKE, plans, -1)
    with pytest.raises(ValueError, match="Unknown transport"):
        w.truth(req, w.SMOKE, [Plan("bad", priority="missing")], 0)
    invalid = plans[-1].moves[0].model_copy(update={"end_min": 510.0})
    with pytest.raises(ValueError, match="extends beyond"):
        w.truth(req, w.SMOKE, [Plan("late", (invalid,))], 0)
