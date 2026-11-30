from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from scripts.latent_flow_benchmark import make_requests
from scripts.replay_latent_shifts import TARGETS, forecast, score
from scripts.replay_quebec_overflow import fit, observation, predict
from services.api.hybrid_app import create_app


def test_replay_matches_cockpit_and_rejects_incomplete_or_leaked_observations(
    tmp_path: Path,
) -> None:
    req = make_requests(181, 1, 78)[0]
    raw = req.model_dump(mode="json")
    issued = forecast([raw])
    with TestClient(
        create_app(latent_database=tmp_path / "initial.sqlite", clock=lambda: req.origin.at)
    ) as client:
        response = client.post(
            "/hybrid/latent/scenarios", json={**raw, "plans": [], "generate_plans": False}
        )
        assert response.status_code == 200
        saved = response.json()
        keep = saved["plans"][0]
        archived = client.get("/hybrid/latent/scenarios/" + saved["forecast_id"]).json()
    assert issued[0]["graph_sha256"] == archived["graph_sha256"]
    assert issued[0]["heads_sha256"] == archived["heads_sha256"]
    assert issued[0]["first"] == keep["first_incident_mass"]
    assert issued[0]["risks"] == keep["risks"]
    with pytest.raises(ValueError, match="duplicate or out of order"):
        forecast([raw, raw])
    leaked = deepcopy(raw)
    leaked["origin"]["history"][-1]["available_at"] = (
        req.origin.at + timedelta(minutes=1)
    ).isoformat()
    with pytest.raises(ValueError, match="origin|available|received"):
        forecast([leaked])
    frames: list[dict[str, Any]] = []
    for i in range(8):
        at = req.origin.at + timedelta(minutes=30 * (1 + i))
        wards = {w.id: dict(zip(TARGETS, [0, 0, 0.0], strict=True)) for w in req.origin.wards}
        frames.append(
            {
                "at": at.isoformat(),
                "available_at": (at + timedelta(minutes=7)).isoformat(),
                "wards": wards,
            }
        )
    raw_y = {
        "hospital_id": req.origin.hospital_id,
        "origin_at": req.origin.at.isoformat(),
        "frames": frames,
        "new_action_during_followup": False,
    }
    unknown = score(issued, [{**raw_y, "new_action_during_followup": None}])
    assert unknown["counts"]["exposure_unknown_descriptive"] == 1
    assert unknown["scored"] == 0 and unknown["mean_site_window_brier"] is None
    assert score(issued, [])["missing_truth"] == 1
    assert score(issued, [raw_y])["counts"]["no_new"] == 1
    actual = score([archived], [raw_y])
    assert actual["scored"] == 1 and actual["counts"]["matched_live_server_delivery"] == 1
    assert actual["mean_site_window_brier"] == score(issued, [raw_y])["mean_site_window_brier"]
    # After crossing below threshold, two wards simultaneously re-cross in slot three.
    ids = issued[0]["unit_ids"]
    for uid in ids[:2]:
        frames[2]["wards"][uid]["waiting"] = req.thresholds[uid].queue_patients
    manual = deepcopy(issued)
    first = np.zeros_like(manual[0]["first"])
    first[2, 1, 0] = 1.0
    manual[0].update(first=first.tolist(), no_new=0.0)
    result = score(manual, [raw_y])
    assert result["counts"]["exact_given_incident"] == 1
    assert result["first_observed_lead_minutes_median"] == 90
    with pytest.raises(ValueError, match="duplicate"):
        score(issued, [raw_y, raw_y])
    del frames[1]["wards"][ids[0]]
    with pytest.raises(ValueError, match="cover"):
        score(issued, [raw_y])


def _clock_case() -> tuple[dict[str, Any], dict[str, Any]]:
    origin = datetime(2026, 11, 2, 10, tzinfo=UTC)
    ends = [(origin + timedelta(minutes=30 * (i + 1))).isoformat() for i in range(8)]
    mass = np.zeros((8, 1, 3))
    mass[0, 0, 0] = 1
    f = {
        "hospital_id": "site",
        "origin_at": origin.isoformat(),
        "observed_at": origin.isoformat(),
        "issued_at": origin.isoformat(),
        "target_times": ends,
        "limits": [[5, 12, 60]],
        "unit_ids": ["u"],
        "initial": [[0, 0, 0]],
        "no_new": 0.0,
        "first": mass.tolist(),
        "risks": np.zeros_like(mass).tolist(),
    }
    y = {
        "hospital_id": "site",
        "origin_at": origin.isoformat(),
        "new_action_during_followup": False,
        "frames": [
            {
                "at": at,
                "available_at": at,
                "wards": {"u": {"waiting": 0, "occupied": 0, "nursing_backlog_minutes": 0.0}},
            }
            for at in ends
        ],
    }
    return f, y


@pytest.mark.parametrize(
    ("minute", "kind"),
    [(7, "first_straddled_issue"), (30, "first_already_occurred"), (35, "first_already_occurred")],
)
def test_past_or_straddling_first_event_cannot_help_alert_score(minute: int, kind: str) -> None:
    forecast_row, truth = _clock_case()
    t = datetime.fromisoformat(forecast_row["origin_at"])
    forecast_row["issued_at"] = (t + timedelta(minutes=minute)).isoformat()
    truth["frames"][0]["wards"]["u"]["waiting"] = 5
    # A later actual re-entry does not make the old first-event alert prospective.
    truth["frames"][2]["wards"]["u"]["waiting"] = 8
    result = score([forecast_row], [truth])
    assert result["counts"][kind] == 1
    assert result["counts"].get("true_alert", 0) == 0
    assert result["first_observed_lead_minutes_median"] is None
    assert result["counts"]["windows_with_future_levels"] == 1


@pytest.mark.parametrize(
    ("minute", "outcome"), [(7, "unresolved_first_alerts"), (35, "false_alert")]
)
def test_future_alarm_is_counted_when_actual_first_incident_falls_earlier(
    minute: int, outcome: str
) -> None:
    f, y = _clock_case()
    start = datetime.fromisoformat(f["origin_at"])
    f["issued_at"] = (start + timedelta(minutes=minute)).isoformat()
    f["first"][0][0][0] = 0.0
    f["first"][2][0][0] = 1.0
    y["frames"][0]["wards"]["u"]["waiting"] = 5
    # Actual re-entry in the nominated future cell does not make this a first onset.
    y["frames"][2]["wards"]["u"]["waiting"] = 5
    result = score([f], [y])
    counts = result["counts"]
    assert counts["prospective_first_alerts"] == counts[outcome] == 1
    assert counts.get("true_alert", 0) == 0
    assert result["first_observed_lead_minutes_median"] is None


def test_lead_uses_emission_and_requires_probability_on_prospective_slots() -> None:
    f, y = _clock_case()
    t = datetime.fromisoformat(f["origin_at"])
    f["issued_at"] = (t + timedelta(minutes=35)).isoformat()
    y["frames"][2]["wards"]["u"]["waiting"] = 5
    result = score([f], [y])
    assert result["counts"]["missed"] == 1 and result["counts"]["true_alert"] == 0
    f["first"][0][0][0] = 0.0
    f["first"][2][0][0] = 1.0
    result = score([f], [y])
    assert result["counts"]["true_alert"] == 1
    assert result["counts"]["exact_given_incident"] == 1
    assert result["first_possible_lead_minutes_median"] == 25
    assert result["first_observed_lead_minutes_median"] == 55
    assert result["counts"]["past_slots"] == 1
    assert result["counts"]["straddling_slots"] == 1


def test_initial_truth_is_independent_of_bridge_and_labels_match_target_clock() -> None:
    f, y = _clock_case()
    start = datetime.fromisoformat(f["origin_at"])
    f["observed_at"] = (start - timedelta(minutes=7)).isoformat()
    y["frames"][0]["wards"]["u"]["waiting"] = 6
    result = score([f], [y])
    assert result["counts"]["missing_initial_truth_for_onset"] == 1
    assert (
        result["counts"]["prospective_first_alerts"]
        == result["counts"]["unresolved_first_alerts"]
        == 1
    )
    assert result["counts"].get("true_alert", 0) == 0
    assert result["mean_site_window_brier"] == [1 / 8, 0.0, 0.0]
    y["origin_observation"] = {
        "at": start.isoformat(),
        "available_at": (start + timedelta(minutes=72)).isoformat(),
        "wards": {"u": {"waiting": 6, "occupied": 0, "nursing_backlog_minutes": 0.0}},
    }
    # This independent measurement reveals the threshold was already exceeded at issue.
    result = score([f], [y])
    assert result["counts"]["no_new"] == 1
    assert result["counts"]["false_alert"] == 1
    wrong = deepcopy(f)
    wrong["target_times"][0] = f["target_times"][1]
    with pytest.raises(ValueError, match="instants"):
        score([wrong], [y])
    y["origin_observation"]["at"] = f["observed_at"]
    with pytest.raises(ValueError, match="decision instant"):
        score([f], [y])


def test_disjoint_cohort_is_fixed_before_reading_labels_and_old_issuance_is_unknown() -> None:
    f, y = _clock_case()
    t = datetime.fromisoformat(f["origin_at"])
    revised = deepcopy(f)
    revised["issued_at"] = (t + timedelta(minutes=7)).isoformat()
    # Distinct issuances can be linked to the same eight dated outcomes.
    disjoint = score([revised, f], [y])
    assert disjoint["selected"] == 1 and disjoint["overlapping_issues_excluded"] == 1
    assert disjoint["counts"]["prospective_slots"] == 8
    together = score([revised, f], [y], all_issues=True)
    assert together["selected"] == 2 and together["counts"]["prospective_slots"] == 15
    with pytest.raises(ValueError, match="Duplicate"):
        score([f, f], [y])
    legacy = {k: v for k, v in f.items() if k not in {"issued_at", "target_times", "observed_at"}}
    out = score([legacy], [y])
    assert out["counts"]["unknown_issue_time"] == 1
    assert out["first_observed_lead_minutes_median"] is None and out["persistence_brier"] is None

    # A later origin with truth does not replace an earlier, independently preselected missing one.
    delayed = deepcopy(f)
    z = deepcopy(y)
    step = timedelta(minutes=7)
    for k in ("issued_at", "origin_at", "observed_at"):
        delayed[k] = (t + step).isoformat()
    z["origin_at"] = delayed["origin_at"]
    delayed["target_times"] = [
        (datetime.fromisoformat(at) + step).isoformat() for at in f["target_times"]
    ]
    for frame, at in zip(z["frames"], delayed["target_times"], strict=True):
        frame.update(at=at, available_at=at)
    out = score([f, delayed], [z])
    assert out["matched_truth"] == 0 and out["missing_truth"] == 1
    out = score([f, delayed], [z], all_issues=True)
    assert out["matched_truth"] == 1 and out["missing_truth"] == 1


def test_archived_live_scores_from_delivery_while_replay_uses_the_simulated_issue() -> None:
    f, y = _clock_case()
    start = datetime.fromisoformat(f["origin_at"])
    y["frames"][0]["wards"]["u"]["waiting"] = 5
    archived = {
        "hospital_id": "site",
        "forecast_id": "sealed",
        "mode": "live",
        "decision_at": start.isoformat(),
        "issued_at": start.isoformat(),
        "delivered_at": (start + timedelta(minutes=35)).isoformat(),
        "observed_at": start.isoformat(),
        "target_times": f["target_times"],
        "unit_ids": f["unit_ids"],
        "limits": f["limits"],
        "observed_state": f["initial"],
        "plans": [
            {
                "id": "no_op",
                "risks": f["risks"],
                "first_incident_mass": f["first"],
                "no_new_incident_probability": 0.0,
            }
        ],
    }
    metrics = score([archived], [y])
    assert metrics["counts"]["first_already_occurred"] == 1
    assert metrics["counts"].get("true_alert", 0) == 0
    assert metrics["counts"]["matched_live_server_delivery"] == 1
    assert score([{**archived, "mode": "replay"}], [y])["first_observed_lead_minutes_median"] == 30
    assert score([{**archived, "delivered_at": None}], [y])["counts"]["unknown_issue_time"] == 1
    with pytest.raises(ValueError, match="precedes"):
        score([{**archived, "delivered_at": (start - timedelta(minutes=2)).isoformat()}], [y])


def test_delayed_frozen_replay_keeps_both_revisions_and_explicit_future_target_instants() -> None:
    req = make_requests(181, 1, 78)[0]
    before = req.model_dump(mode="json")
    after = deepcopy(before)
    after_time = (req.origin.at + timedelta(minutes=7)).isoformat()
    after["origin"]["at"] = after_time
    after["origin"]["history"][-1]["available_at"] = after_time
    emitted = forecast([before, after])
    assert len(emitted) == 2
    assert emitted[0]["observed_at"] == emitted[1]["observed_at"]
    assert emitted[1]["issued_at"] == after_time
    assert emitted[1]["target_times"][0] == (req.origin.at + timedelta(minutes=37)).isoformat()
    assert (
        emitted[1]["target_times"][-1]
        == (req.origin.at + timedelta(hours=4, minutes=7)).isoformat()
    )


def test_quebec_predictions_ignore_future_and_count_reentry() -> None:
    assert observation({0: 101, 1: 110, 2: 100, 3: 101, 4: 102}, 0) == (3, False)
    assert observation({0: 0, 1: 99, 2: 100, 3: 80, 4: 90}, 0) == (0, True)
    assert observation({0: 99, 1: 101, 3: 90, 4: 90}, 0) is None
    start = datetime(2026, 10, 8, 16, tzinfo=UTC)
    hour = int(start.timestamp() // 3600)
    data: dict[str, dict[int, float]] = {
        "a": {i: (88 if i % 4 else 110) for i in range(hour - 200, hour + 8)}
    }
    params = fit(data)
    pred = predict(data, {"a": "region"}, start, params)
    assert len(pred) == 1 and pred[0]["lag"] == 1
    for k in range(hour, hour + 8):
        data["a"][k] = 800
    assert predict(data, {"a": "region"}, start, params) == pred
