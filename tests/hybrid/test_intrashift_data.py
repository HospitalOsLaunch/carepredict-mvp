"""Time boundaries, matched conditions and integrity of MAIN-H4-12 development probes."""

from collections import Counter
from datetime import timedelta
from pathlib import Path
from shutil import copyfile

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import available_staff, initial_state
from scripts import intrashift_data as d
from scripts.latent_regime_data import draw
from scripts.latent_resource_training_data import plans


def test_fresh_chronological_censuses_and_switch_boundaries() -> None:
    site = 12100
    today = d.origin(site, 0)
    seen: set[str] = set()
    for day in range(-d.WARM, 1):
        req = d.origin(site, day)
        assert req.origin.at == d.DAY + timedelta(days=day)
        assert req.origin.wards == today.origin.wards
        assert req.origin.edges == today.origin.edges
        assert req.origin.hospital_id == f"S{site}"
        ids = {s.id for s in req.stays}
        assert ids and seen.isdisjoint(ids)
        seen.update(ids)
    assert not d.active("off_on", d.SWITCH - 1) and d.active("off_on", d.SWITCH)
    assert d.active("on_off", d.SWITCH - 1) and not d.active("on_off", d.SWITCH)
    with pytest.raises(ValueError):
        d.origin(11100, 0)
    with pytest.raises(ValueError):
        d.active("unknown", d.SWITCH)


@pytest.mark.parametrize(
    ("changing", "stable", "lag"), [("off_on", "always_off", 1), ("on_off", "always_on", 0)]
)
def test_no_anticipation_and_common_maintenance_randomness(
    changing: str, stable: str, lag: int
) -> None:
    site = 12100
    np.testing.assert_array_equal(d.observed(site, -1, changing), d.observed(site, -1, stable))
    a, b = (d.observed(site, 0, p) for p in (changing, stable))
    # A newly activated peer channel starts with no stored pressure.
    t = d.SWITCH + lag
    np.testing.assert_array_equal(a[:t], b[:t])
    np.testing.assert_array_equal(a[..., 3], b[..., 3])
    assert np.any(a[t:, ..., 4] != b[t:, ..., 4])
    assert d.probe(site, t, a[:t]).model_dump_json() == d.probe(site, t, b[:t]).model_dump_json()
    # The caller cannot corrupt an observation shared across schedules.
    a[:] = 0
    np.testing.assert_array_equal(d.observed(site, 0, changing)[:t], b[:t])


def test_probe_uses_only_observed_stocks_and_preserves_staffing_times() -> None:
    site, tick = 12101, 4
    req = d.origin(site, 0)
    path = d.observed(site, 0, "off_on")
    current = d.probe(site, tick, path[:tick])
    assert current.origin.at == req.origin.at + tick * d.HALF
    assert current.origin.lag_minutes == 0
    assert current.origin.wards == req.origin.wards and current.origin.edges == req.origin.edges
    assert {s.id for s in current.stays}.isdisjoint(s.id for s in req.stays)
    np.testing.assert_array_equal(initial_state(current), path[tick - 1, :, :3])
    assert current.bed_turnover
    dirty = Counter(j.unit_id for j in current.bed_turnover.jobs)
    assert [dirty[w.id] for w in current.origin.wards] == path[tick - 1, :, 6].tolist()
    assert req.origin.commitments
    assert all(m.reference_at == req.origin.at for m in current.origin.commitments)
    np.testing.assert_allclose(
        available_staff(current, ())[: 16 - tick], available_staff(req, ())[tick:]
    )
    staff = available_staff(req, ())
    for i, frame in enumerate(current.origin.history[-tick:]):
        assert frame.available_at == frame.at == req.origin.at + (i + 1) * d.HALF
        for j, w in enumerate(req.origin.wards):
            r = frame.wards[w.id]
            assert [r.waiting, r.occupied, r.nursing_backlog_minutes, r.arrivals] == path[
                i, j, :4
            ].tolist()
            assert r.staffing_delta == pytest.approx(staff[i, j] - w.nurses)
    with pytest.raises(ValueError, match="prefix"):
        d.probe(site, tick, path)
    damaged = path[:tick].copy()
    damaged[-1, 0, 7] += 1
    with pytest.raises(ValueError, match="inconsistent"):
        d.probe(site, tick, damaged)


def test_controls_match_scalar_pair_and_reject_wrong_panel_request_or_bytes(tmp_path: Path) -> None:
    site, tick, panel = 12100, d.SWITCH, "off_on"
    req = d.probe(site, tick, d.observed(site, 0, panel)[:tick])
    d.generate(tmp_path, site, panel, tick, req)
    values = d.controls(tmp_path, site, panel, tick, req)
    assert values.shape == (d.DRAWS, len(plans(req)), 16, 3, 8)
    scalar = draw(req, site, 32 + tick, 1)
    np.testing.assert_array_equal(values[0], scalar[1])
    np.testing.assert_array_equal(scalar[0, :, 0], scalar[1, :, 0])
    np.testing.assert_array_equal(scalar[0, ..., 3], scalar[1, ..., 3])
    assert np.any(scalar[0] != scalar[1])
    file = d.file_for(tmp_path, site, panel, tick)
    copyfile(file, d.file_for(tmp_path, site, "always_off", tick))
    with pytest.raises(ValueError, match="stale"):
        d.controls(tmp_path, site, "always_off", tick, req)
    with pytest.raises(ValueError, match="stale"):
        d.controls(tmp_path, site, panel, tick, req.model_copy(update={"samples": 8}))
    with np.load(file, allow_pickle=False) as data:
        arrays = dict(data)
    arrays["truth"][0, 0, 0, 0, 0] += 1
    np.savez(file, **arrays)
    with pytest.raises(ValueError, match="stale"):
        d.controls(tmp_path, site, panel, tick, req)
