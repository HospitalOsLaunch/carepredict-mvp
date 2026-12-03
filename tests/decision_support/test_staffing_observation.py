from datetime import timedelta
from pathlib import Path

import pytest

from hospitalos.decision_support.snapshot import snapshot_from_fixture
from hospitalos.decision_support.staffing_observation import (
    calibration,
    interpolate,
    staffing_observation,
)
from scripts.score_staffing_observations import score
from web.decision.staffing_journal import StaffingJournal

FX = Path(__file__).parent / "fixtures"


def test_baseline_only_and_immutable_forecast(nominal, auto, tmp_path):
    original = auto.model_dump_json()
    doc = staffing_observation("nominal_auto", nominal, auto)
    assert auto.model_dump_json() == original
    baseline = next(e for e in auto.bundle.evaluations if e.plan.is_baseline)
    assert doc["baseline_plan_id"] == baseline.plan.plan_id
    assert len(doc["hours"]) == 4 and not doc["studied_shift"]
    for h, row in enumerate(doc["hours"], 2):
        point = baseline.trajectory[h]
        assert row["start"] == (nominal.as_of + timedelta(hours=h)).isoformat()
        assert (
            row["signed_deficit_minutes"]
            == round(point.demand_minutes["IDE"]) - 60 * point.staff_scheduled["IDE"]
        )
        assert 0 <= row["probability"] <= 1 and row["expected_uncovered_minutes"] >= 0
    assert (
        staffing_observation("no_action", nominal, auto)["observation_id"] != doc["observation_id"]
    )
    path = tmp_path / "archive.sqlite3"
    journal = StaffingJournal(path)
    journal.record(doc)
    journal.record(staffing_observation("nominal_auto", nominal, auto))
    assert StaffingJournal(path).get(doc["observation_id"]) == doc
    assert score(path, [], nominal.as_of + timedelta(hours=7))[doc["model_version"]]["missing"] == 4


def test_no_numbers_on_incomplete_or_stale_inputs(nominal, auto):
    incomplete = snapshot_from_fixture(FX / "insufficient_data.json")
    assert not staffing_observation("other", incomplete, auto)["hours"]
    assert not staffing_observation(
        "nominal", nominal, auto.model_copy(update={"baseline_plan_id": None})
    )["hours"]


def test_isotonic_knots_and_clipped_endpoints():
    for key in ("risk", "severity"):
        curve = calibration()[key]
        x, y = curve["x"], curve["y"]
        assert len(x) == len(y) and all(a < b for a, b in zip(x, x[1:], strict=False))
        assert all(a <= b for a, b in zip(y, y[1:], strict=False))
        assert [interpolate(curve, v) for v in x] == pytest.approx(y)
        assert interpolate(curve, x[0] - 1) == y[0]
        assert interpolate(curve, x[-1] + 1) == y[-1]
        assert interpolate(curve, (x[3] + x[4]) / 2) == pytest.approx((y[3] + y[4]) / 2)


def test_compare_only_observed_hours_under_maintained_baseline(nominal, auto, tmp_path):
    path = tmp_path / "forecasts.sqlite3"
    doc = staffing_observation("nominal", nominal, auto)
    StaffingJournal(path).record(doc)
    end = nominal.as_of + timedelta(hours=9)
    common = {
        "observation_id": doc["observation_id"],
        "available_at": end.isoformat(),
        "observed_uncovered_minutes": 30,
        "baseline_maintained": True,
    }
    row = dict(common, start=doc["hours"][0]["start"])
    changed = dict(common, start=doc["hours"][1]["start"], baseline_maintained=False)
    correction = dict(
        row, available_at=(end + timedelta(hours=1)).isoformat(), observed_uncovered_minutes=40
    )
    result = score(path, [correction, changed, row, row], end)[doc["model_version"]]
    assert (result["due"], result["missing"], result["changed_plan"], result["scored"]) == (
        4,
        2,
        1,
        1,
    )
    assert result["brier"] == pytest.approx(doc["hours"][0]["probability"] ** 2)
    after = score(path, [row, correction], end + timedelta(hours=1))[doc["model_version"]]
    assert after["brier"] == pytest.approx((1 - doc["hours"][0]["probability"]) ** 2)
