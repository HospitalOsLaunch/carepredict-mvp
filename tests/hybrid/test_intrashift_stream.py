"""Half-hour evidence must follow receipt time, recurrence and physical stocks."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.regime import Array, estimate
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import heads
from scripts.intrashift_stream import STEP, Observation, Stream
from scripts.latent_bed_turnover_data import redate
from scripts.latent_regime import Models
from scripts.latent_regime_data import draw, request
from scripts.latent_residual_fit import Bundle, batch


@pytest.fixture(scope="module")
def models() -> Models:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(512)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        for net in nets.values():
            torch.nn.init.normal_(net.out.weight, std=0.2)
        return Models(
            Bundle(GraphWorld(), heads(), nets, datetime(2026, 9, 1, tzinfo=UTC)), "weights"
        )


@pytest.fixture(scope="module")
def factual() -> tuple[ScenarioRequest, Array]:
    req = request(11100, 0)
    return req, draw(req, 11100, 0, 0)[1, 0]


def observations(req: ScenarioRequest, path: Array) -> list[Observation]:
    rows = []
    for i, row in enumerate(path):
        end = req.origin.at + (i + 1) * STEP
        rows.append((i, row, end, end))
    return rows


def test_late_gap_persists_and_releases_exact_prefix_once(
    models: Models, factual: tuple[ScenarioRequest, Array], tmp_path: Path
) -> None:
    req, path = factual
    site = req.origin.hospital_id
    rows = observations(req, path)
    _, _, release, _ = rows[1]
    receipt = rows[5][3]
    before = receipt - timedelta(microseconds=1)
    file = tmp_path / "history.sqlite"
    with closing(Stream(file, models)) as s:
        assert s.append_many(req, "no_op", [rows[0], *rows[2:6]]) == 5
        early = s.as_of(site, before)
        assert (early.intervals, early.pending, early.received, early.shifts) == (1, 3, 4, 1)
        assert s.completed(site, receipt) == []
        assert s.as_of(site, receipt, cadence="shift").intervals == 0
    with closing(Stream(file, models)) as s:
        assert s.append(req, "no_op", 1, path[1], release, receipt)
        assert not s.append(req, "no_op", 1, path[1], release, receipt + STEP)
        assert early == s.as_of(site, before)
        now = s.as_of(site, receipt.astimezone(timezone(timedelta(hours=1))))
        assert (now.intervals, now.pending, now.received, now.shifts) == (6, 0, 6, 1)
        assert [e.recorded for e in s.intervals(site, receipt)] == [rows[0][3], *([receipt] * 5)]
        with pytest.raises(ValueError, match="backdated"):
            s.append(req, "no_op", *rows[1])
        with pytest.raises(ValueError, match="Conflicting"):
            s.append(req, "no_op", 1, path[1] + np.eye(3, 8, 2), release, receipt)
        assert s.as_of("other", receipt).received == 0
    with closing(Stream(file, replace(models, key="different"))) as s:
        assert s.as_of(site, receipt).intervals == 0
        assert s.append(req, "no_op", *rows[0])


def test_whole_shift_matches_previous_filter_and_does_not_double_count(
    models: Models, factual: tuple[ScenarioRequest, Array]
) -> None:
    req, path = factual
    site = req.origin.hospital_id
    rows = observations(req, path)
    end = rows[-1][3]
    expected = models.evidence(req, path, executed="no_op", released=end, recorded=end)
    with closing(Stream(":memory:", models)) as s:
        assert s.append_many(req, "no_op", reversed(rows)) == 16
        assert s.completed(site, end) == [expected]
        assert not s.completed(site, end - timedelta(microseconds=1))
        intervals = s.intervals(site, end)
        assert all(e.end - e.start == STEP for e in intervals)
        assert sum(e.trials for e in intervals) == expected.trials
        with patch("scripts.intrashift_stream.prediction", side_effect=AssertionError):
            for model in ("graph", "linear"):
                whole = s.as_of(site, end, model, "shift")
                live = s.as_of(site, end, model)
                assert whole.observations == 1 and live.observations == req.steps
                assert whole.intervals == live.intervals == req.steps
                assert whole.trials == live.trials == expected.trials
                assert whole.posterior == estimate([expected], model, end).posterior
                assert live.posterior == estimate(intervals, model, end).posterior
                np.testing.assert_allclose(
                    np.sum([e.scores(model) for e in intervals], axis=0),
                    expected.scores(model),
                    atol=2e-5,
                    rtol=0,
                )


def test_future_changes_and_import_order_cannot_alter_past(
    models: Models, factual: tuple[ScenarioRequest, Array]
) -> None:
    req, path = factual
    site = req.origin.hospital_id
    changed = path.copy()
    changed[6:, :, 2] += 10000
    rows = observations(req, path)
    with (
        closing(Stream(":memory:", models)) as one,
        closing(Stream(":memory:", models)) as all_rows,
        closing(Stream(":memory:", models)) as changed_rows,
    ):
        all_rows.append_many(req, "no_op", rows)
        changed_rows.append_many(req, "no_op", observations(req, changed))
        for item in rows:
            one.append(req, "no_op", *item)
            at = item[3]
            assert one.intervals(site, at) == all_rows.intervals(site, at)
            if item[0] < 6:
                assert one.intervals(site, at) == changed_rows.intervals(site, at)
        assert one.intervals(site, at) != changed_rows.intervals(site, at)


def test_new_shift_does_not_consume_a_previous_gap(
    models: Models, factual: tuple[ScenarioRequest, Array]
) -> None:
    req, path = factual
    next_req = request(11100, 1)
    rows = observations(req, path)
    newer = observations(next_req, draw(next_req, 11100, 1, 0)[1, 0])
    site = req.origin.hospital_id
    at = newer[-1][3]
    with closing(Stream(":memory:", models)) as s:
        s.append_many(req, "no_op", rows[1:])
        s.append_many(next_req, "no_op", newer)
        state = s.as_of(site, at)
        assert (state.pending, state.shifts, state.intervals) == (15, 1, 16)
        assert len(s.completed(site, at)) == 1
        s.append(req, "no_op", 0, path[0], rows[0][2], at + STEP)
        assert s.as_of(site, at) == state
        assert s.as_of(site, at + STEP).intervals == 32
        assert [e.start for e in s.completed(site, at + STEP)] == [
            req.origin.at,
            next_req.origin.at,
        ]


def test_reject_conflicts_and_malformed_buffered_rows_atomically(
    models: Models, factual: tuple[ScenarioRequest, Array]
) -> None:
    req, path = factual
    site = req.origin.hospital_id
    rows = observations(req, path)
    t = rows[-1][3]
    with closing(Stream(":memory:", models)) as s:
        shifted = path[3].copy()
        shifted[:, 0] += 1
        with pytest.raises(ValueError, match="adjacent"):
            s.append_many(req, "no_op", [rows[2], (3, shifted, t, t)])
        assert not s.as_of(site, t).received
        for invalid in (-path[1] - 1, path[1] + 0.5, path[1] * np.nan, path[1][:, :4]):
            with pytest.raises(ValueError):
                s.append(req, "no_op", 1, invalid, t, t)
        for index, release, recorded in (
            (-1, t, t),
            (req.steps, t, t),
            (1, req.origin.at, t),
            (1, t, t - STEP),
            (1, t, t.replace(tzinfo=None)),
        ):
            with pytest.raises(ValueError):
                s.append(req, "no_op", index, path[1], release, recorded)
        with pytest.raises(ValueError, match="Unknown"):
            s.append(req, "unknown", *rows[1])
        assert s.append(req, "no_op", *rows[1])
        with pytest.raises(ValueError, match="Conflicting"):
            s.append(req, "clean-U0", *rows[0])
        later = ScenarioRequest.model_validate(redate(req.model_dump(), STEP))
        with pytest.raises(ValueError, match="overlapping"):
            s.append(later, "no_op", *rows[1])
        with pytest.raises(ValueError):
            s.as_of(site, t, cadence="both")
        with pytest.raises(ValueError):
            s.as_of(site, t, model="unknown")


def test_prefix_opt_in_and_dated_executed_staffing(models: Models) -> None:
    req = request(11100, 1)
    path = draw(req, 11100, 1, 0)[1, 0]
    b = models.bundle
    with pytest.raises(ValueError):
        batch(req, path[None, None, :3], b.base, b.weights, factual_plan="no_op")
    for invalid in (path[:0], np.concatenate((path, path[:1]))):
        with pytest.raises(ValueError):
            batch(req, invalid[None, None], b.base, b.weights, factual_plan="no_op", prefix=True)
    raw = req.model_dump()
    candidate = next(p for p in raw["plans"] if p["id"] == "nurse")
    candidate["reference_at"] = req.origin.at - timedelta(minutes=15)
    rows = observations(req, path)
    with closing(Stream(":memory:", models)) as s:
        with pytest.raises(ValueError, match="Expired"):
            s.append(ScenarioRequest.model_validate(raw), "nurse", *rows[1])
        for move in candidate["moves"]:
            move["start_min"] += 15
            move["end_min"] += 15
        aligned = ScenarioRequest.model_validate(raw)
        s.append_many(aligned, "nurse", rows)
        t = rows[-1][3]
        actual = s.completed(req.origin.hospital_id, t)[0]
        expected = models.evidence(req, path, executed="nurse", released=t, recorded=t)
        assert actual.graph == expected.graph and actual.linear == expected.linear


def test_dirty_balance_at_origin_gap_and_corrected_receipt(models: Models) -> None:
    from hospitalos.latent_world.scenarios import initial_state
    from scripts.latent_residual_fit import initial_dirty

    req = request(11101, 0)
    site = req.origin.hospital_id
    row = np.zeros((3, 8))
    row[:, :3] = initial_state(req)
    row[:, 6] = initial_dirty(req)
    row[:, 7] = [w.beds for w in req.origin.wards] - row[:, 1] - row[:, 6]
    bad = row.copy()
    bad[1, 6:] += [1, -1]
    at = req.origin.at + STEP
    later = at + STEP
    fixed = later + STEP
    with closing(Stream(":memory:", models)) as s:
        with pytest.raises(ValueError, match="Dirty bed"):
            s.append(req, "no_op", 0, bad, at, at)
        with pytest.raises(ValueError, match="Dirty bed"):
            models.evidence(
                req,
                np.repeat(bad[None], req.steps, axis=0),
                executed="no_op",
                released=at + 16 * STEP,
                recorded=at + 16 * STEP,
            )
        assert s.append(req, "no_op", 1, bad, later, later)
        pending = s.as_of(site, later)
        with pytest.raises(ValueError, match="Dirty bed"):
            s.append(req, "no_op", 0, row, at, fixed)
        assert s.as_of(site, fixed).intervals == 0
        s.append_many(
            req, "no_op", [(0, row, at, fixed), (1, row, later, fixed)], correct_pending=True
        )
        assert s.as_of(site, later) == pending
        assert s.as_of(site, fixed).intervals == 2
        with pytest.raises(ValueError, match="Conflicting"):
            s.append_many(req, "no_op", [(1, bad, later, fixed + STEP)], correct_pending=True)
