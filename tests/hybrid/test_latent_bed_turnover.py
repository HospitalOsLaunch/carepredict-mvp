from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.scenario_contract import (
    BedTurnover,
    CleaningPriority,
    ConfirmedCleaningPriority,
    DirtyBed,
    ScenarioRequest,
)
from hospitalos.latent_world.scenarios import (
    common_tape,
    heads,
    latent_path,
    readout_features,
    simulate,
)
from hospitalos.latent_world.turnover import TurnoverPaths
from scripts.latent_bed_turnover_benchmark import check_conservation, graph
from scripts.latent_bed_turnover_data import eight_hours, shifts
from services.api.hybrid_app import create_app


def test_shared_team_respects_service_release_and_dated_commitments() -> None:
    at = datetime(2026, 6, 1, 8, tzinfo=UTC)
    jobs = (
        DirtyBed(
            unit_id="A",
            bed_id="busy",
            dirty_since=at - timedelta(hours=1),
            started_at=at - timedelta(minutes=10),
            expected_ready_at=at + timedelta(minutes=45),
        ),
        DirtyBed(unit_id="B", bed_id="first", dirty_since=at - timedelta(minutes=30)),
        DirtyBed(unit_id="A", bed_id="second", dirty_since=at - timedelta(minutes=10)),
    )
    public = BedTurnover(
        observed_at=at, available_at=at, teams=1, service_minutes={"A": 30.0, "B": 30.0}, jobs=jobs
    )
    confirmed = ConfirmedCleaningPriority(
        unit_id="A", start_at=at, end_at=at + timedelta(hours=2), available_at=at
    )
    keep = TurnoverPaths(public, ("A", "B"), 1, None, 0)
    inherited = TurnoverPaths(
        public.model_copy(update={"confirmed_priority": confirmed}), ("A", "B"), 1, None, 0
    )
    # Received at +50 min. A new priority must not change the assignment made at +45.
    late = TurnoverPaths(
        public, ("A", "B"), 1, CleaningPriority(unit_id="A", start_min=0, end_min=90), 50
    )
    for path in (keep, inherited, late):
        assert path.advance(30, np.array([[1.0, 0.0]])).tolist() == [[3.0, 1.0]]
        assert path.advance(60, np.zeros((1, 2))).tolist() == [[2.0, 1.0]]
    assert keep.advance(90, np.zeros((1, 2))).tolist() == [[2.0, 0.0]]
    assert late.advance(90, np.zeros((1, 2))).tolist() == [[2.0, 0.0]]
    assert inherited.advance(90, np.zeros((1, 2))).tolist() == [[1.0, 1.0]]
    for path in (keep, inherited, late):
        assert path.advance(200, np.zeros((1, 2))).tolist() == [[0.0, 0.0]]


def test_all_three_outputs_reach_admissions_and_work_without_fabricating_beds() -> None:
    req = next(shifts(2143))
    req = req.model_copy(update={"flow_readout": "full_state"})
    coefficients = heads()
    tape = common_tape(req, coefficients)
    initial = latent_path(graph(), req, ())
    widths = [w.beds for w in req.origin.wards]
    beds = np.array(widths)
    base = simulate(req, graph(), (), coefficients, tape)
    assert "full_state" in coefficients["turnover_readouts"]
    for k in (0, 1, 2):
        altered = initial.copy()
        altered[:, :, k] += 3 * beds * (30 if k == 2 else 1)
        with patch("hospitalos.latent_world.scenarios.latent_path", return_value=altered):
            perturbed = simulate(req, graph(), (), coefficients, tape)
        assert not np.array_equal(base[..., 2], perturbed[..., 2])
        check_conservation(req, perturbed)
    f = readout_features(np.ones((2, 4)), initial[0], beds, "full_state")
    np.testing.assert_allclose(f[:, -2:], initial[0, :, :2] / beds[:, None])
    with patch("hospitalos.latent_world.scenarios.latent_path", side_effect=AssertionError):
        independently = simulate(
            req.model_copy(update={"flow_readout": "no_latent"}), graph(), (), coefficients, tape
        )
    check_conservation(req, independently)


@pytest.mark.parametrize("lag", [0, 7])
def test_h8_preserves_each_h4_future_and_no_graph_control(lag: int) -> None:
    short = next(shifts(2146))
    short = short.model_copy(
        update={
            "origin": short.origin.model_copy(
                update={"at": short.origin.at + timedelta(minutes=lag)}
            )
        }
    )
    long = eight_hours(short)
    w = heads()
    p = short.plans[0]
    for mode in ("work_only", "action_state", "action_observed"):
        predictions = []
        for req in (short, long):
            r = req.model_copy(update={"flow_readout": mode})
            tape = common_tape(r, w)
            if mode == "action_observed":
                with patch(
                    "hospitalos.latent_world.scenarios.latent_path", side_effect=AssertionError
                ):
                    path = simulate(r, graph(), p.moves, w, tape, p.cleaning_priority)
            else:
                path = simulate(r, graph(), p.moves, w, tape, p.cleaning_priority)
            check_conservation(r, path)
            predictions.append(path)
        np.testing.assert_array_equal(predictions[0], predictions[1][: len(predictions[0])])


def test_paired_action_readout_reacts_to_the_network_and_to_cleaning_state() -> None:
    req = next(shifts(2147)).model_copy(update={"flow_readout": "action_state"})
    w = heads()
    tape = common_tape(req, w)
    before = latent_path(graph(), req, ())
    nominal = simulate(req, graph(), (), w, tape)
    for k in range(3):
        change = before.copy()
        change[:, :, k] += 10 if k < 2 else 120
        with patch("hospitalos.latent_world.scenarios.latent_path", return_value=change):
            altered = simulate(req, graph(), (), w, tape)
        assert not np.array_equal(nominal[..., 2], altered[..., 2])
        check_conservation(req, altered)
    no_jobs = req.model_copy(update={"bed_turnover": None})
    assert not np.array_equal(nominal[..., 2], simulate(no_jobs, graph(), (), w, tape)[..., 2])


def test_h8_cockpit_replay_h4_compatibility_and_live_elapsed_plan(tmp_path: Path) -> None:
    req = eight_hours(next(shifts(2144)))
    at = req.origin.at
    data = req.model_dump(mode="json")
    after = {
        "id": "late-clean",
        "moves": [],
        "cleaning_priority": {"unit_id": "U1", "start_min": 245, "end_min": 415},
        "reference_at": at.isoformat(),
    }
    data["plans"].append(after)
    data["flow_readout"] = "full_state"
    with TestClient(
        create_app(latent_database=tmp_path / "db", clock=lambda: at + timedelta(minutes=7))
    ) as client:
        replay = client.post("/hybrid/latent/scenarios/replay", json=data)
        assert replay.status_code == 200, replay.text
        result = replay.json()
        assert len(result["target_times"]) == 16 and result["horizon_hours"] == 8
        assert result["targets"][-2:] == ["beds_awaiting_cleaning_or_in_progress", "ready_beds"]
        assert (
            result["flow_readout"] == "full_state"
            and result["bed_availability"] == "clean_after_discharge"
        )
        for p in result["plans"]:
            for shift in p["examples"]:
                check_conservation(req, np.array(shift)[:, None])
        assert client.get("/hybrid/latent/scenarios/" + result["forecast_id"]).json() == result
        assert client.post("/hybrid/latent/scenarios/replay", json=data).json() == result
        data["bed_turnover"]["jobs"].reverse()
        assert client.post("/hybrid/latent/scenarios/replay", json=data).json() == result
        for p in result["plans"]:
            prob = np.asarray(p["cleaning_block_probability"])
            assert prob.shape == (16, 2) and np.all((prob >= 0) & (prob <= 1))
        data["generate_plans"] = True
        data["plans"] = [
            after,
            {
                **after,
                "id": "expired",
                "cleaning_priority": {"unit_id": "U1", "start_min": 0, "end_min": 30},
            },
        ]
        live = client.post(
            "/hybrid/latent/scenarios", json=data, headers={"Idempotency-Key": "clean-2144"}
        )
        assert live.status_code == 200, live.text
        emitted = live.json()
        assert emitted["elapsed_candidate_ids"] == ["expired"]
        assert (
            next(p for p in emitted["plans"] if p["id"] == "late-clean")["cleaning_priority"][
                "start_min"
            ]
            == 238
        )
        assert emitted["bulletin_coverage_ends_at"] == (at + timedelta(hours=8)).isoformat()
        assert (
            live.json()
            == client.post(
                "/hybrid/latent/scenarios", json=data, headers={"Idempotency-Key": "clean-2144"}
            ).json()
        )
        old = next(shifts(2144)).model_dump(mode="json")
        for field in ("bed_turnover", "horizon_hours", "flow_readout"):
            old.pop(field)
        old["plans"] = []
        legacy = client.post("/hybrid/latent/scenarios/replay", json=old).json()
        assert (
            legacy["bed_availability"] == "immediate_after_discharge"
            and len(legacy["target_times"]) == 8
        )
        assert legacy["flow_readout"] == "legacy_work_only" and len(legacy["targets"]) == 6


def test_census_and_forecast_window_validation() -> None:
    req = next(shifts(2145))
    raw = req.model_dump(mode="json")
    t = raw["bed_turnover"]
    at = req.origin.at
    for mutate in (
        {"bed_turnover": {**t, "available_at": (at + timedelta(minutes=1)).isoformat()}},
        {"bed_turnover": {**t, "observed_at": (at - timedelta(minutes=1)).isoformat()}},
        {"bed_turnover": None},
        {"horizon_hours": 8},
        {
            "plans": [
                {
                    "id": "x",
                    "cleaning_priority": {"unit_id": "U1", "start_min": 200, "end_min": 300},
                }
            ]
        },
        {"plans": [{"id": "empty", "moves": []}]},
    ):
        with pytest.raises(ValidationError):
            ScenarioRequest.model_validate({**raw, **mutate})
    duplicate: dict[str, Any] = {"bed_id": "d", "unit_id": "U0", "dirty_since": at.isoformat()}
    with pytest.raises(ValidationError, match="Duplicate"):
        ScenarioRequest.model_validate(
            {**raw, "bed_turnover": {**t, "jobs": [duplicate, duplicate]}}
        )
    vacant = req.origin.wards[0].beds - int(req.origin.history[-1].wards["U0"].occupied)
    with pytest.raises(ValidationError, match="capacity"):
        ScenarioRequest.model_validate(
            {
                **raw,
                "bed_turnover": {
                    **t,
                    "jobs": [{**duplicate, "bed_id": str(i)} for i in range(vacant + 1)],
                },
            }
        )
