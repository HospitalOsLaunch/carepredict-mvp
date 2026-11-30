from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from hospitalos.latent_world.contract import ForecastRequest
from hospitalos.latent_world.scenario_contract import Candidate, CleaningPriority
from scripts.evaluate_latent_factual_decisions import booked_case, observed_frames
from scripts.evaluate_latent_issued_plans import ENDPOINT
from scripts.latent_bed_turnover_data import realized, shifts
from scripts.replay_latent_shifts import TARGETS, score
from services.api.hybrid_app import create_app

OUTCOME = "/hybrid/latent/outcome"


def post(client: TestClient, path: str, data: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=data)
    response.raise_for_status()
    result: dict[str, Any] = response.json()
    return result


def test_reissues_score_only_the_bound_delivered_arm(tmp_path: Path) -> None:
    req = booked_case(next(shifts(3810)), "transport")
    at = req.origin.at
    times = iter((at, at + timedelta(seconds=1), at, at + timedelta(seconds=2)))
    archives = []
    with TestClient(create_app(clock=times.__next__, latent_database=tmp_path / "archives")) as c:
        for resource in ("smr", "transport"):
            data = req.model_dump(mode="json")
            data.update(generate_plans=True, plans=[], samples=32)
            booking = data["departure_bookings"][0]
            booking["offers"] = [
                offer for offer in booking["offers"] if offer["resource"] == resource
            ]
            archives.append(post(c, ENDPOINT, data))
    first, second = archives
    arm_id = "auto-departure-0"
    arms = [next(p for p in a["plans"] if p["id"] == arm_id) for a in archives]
    assert [a["departure_offers"][0]["resource"] for a in arms] == ["smr", "transport"]
    assert first["forecast_id"] != second["forecast_id"]
    actual = Candidate(id="actual", departure_offer_ids=("transport",))
    frames = observed_frames(req, realized(req, actual, 93100))
    legacy = {
        "hospital_id": req.origin.hospital_id,
        "origin_at": at.isoformat(),
        "executed_plan_id": arm_id,
        "new_action_during_followup": True,
        "frames": frames,
    }
    unmatched = score(archives, [legacy])
    assert unmatched["scored"] == 0 and unmatched["counts"]["unscored_ambiguous_archive"] == 1
    assert unmatched["mean_site_window_brier"] is None
    pinned = {**legacy, "forecast_id": second["forecast_id"], "bundle_id": second["bundle_id"]}
    primary = score(list(reversed(archives)), [pinned], strict_live=True)
    assert primary["selected"] == 1 and primary["counts"]["unscored_different_archive"] == 1
    assert primary["scored"] == 0 and not primary["versioned_live_windows"]
    all_issues = score(archives, [pinned], all_issues=True, strict_live=True)
    only_transport = score([second], [pinned], strict_live=True)
    assert all_issues["scored"] == 1
    assert all_issues["versioned_live_windows"] == only_transport["versioned_live_windows"]
    (record,) = all_issues["versioned_live_windows"]
    assert record["executed_plan_id"] == arm_id and record["forecast_id"] == second["forecast_id"]
    assert record["bundle_id"] == second["bundle_id"] and record["slots_per_unit"] == 16
    for i, unit in enumerate(second["unit_ids"]):
        readings = np.array([[frame["wards"][unit][key] for key in TARGETS] for frame in frames])
        observed = readings >= np.array(second["limits"][i])
        probabilities = np.asarray(arms[1]["risks"])[:, i]
        assert np.allclose(
            record["units"][unit]["brier"], ((probabilities - observed) ** 2).mean(0)
        )
        assert np.allclose(record["units"][unit]["mean_probability"], probabilities.mean(0))
        assert np.allclose(record["units"][unit]["observed_frequency"], observed.mean(0))
    unknown = {**pinned, "executed_plan_id": None, "new_action_during_followup": None}
    out = score([second], [unknown], strict_live=True)
    assert out["scored"] == 0 and out["persistence_brier"] is None
    unbound = score([second], [legacy], strict_live=True)
    assert unbound["scored"] == 0 and unbound["counts"]["unscored_unbound_followup"] == 1
    for wrong in ({"forecast_id": "missing"}, {"bundle_id": "0" * 64}):
        with pytest.raises(ValueError, match="Unmatched"):
            score(archives, [{**pinned, **wrong}], strict_live=True)
    with pytest.raises(ValueError, match="Bundle identity"):
        score([{**second, "heads_sha256": "0" * 64}], [pinned], strict_live=True)
    with pytest.raises(ValueError, match="available after"):
        score(
            [{**second, "graph_available_at": (at + timedelta(days=1)).isoformat()}],
            [pinned],
            strict_live=True,
        )
    with pytest.raises(ValueError, match="versioned live"):
        score([{**second, "mode": "replay"}], [pinned], strict_live=True)
    historic = {k: v for k, v in second.items() if k not in {"bundle_id", "calibration_sha256"}}
    assert score([historic], [legacy])["scored"] == 1
    with pytest.raises(ValueError, match="versioned live"):
        score([historic], [legacy], strict_live=True)


def test_mixed_menu_requires_explicit_exposure_and_seals_calibration(tmp_path: Path) -> None:
    requests = list(shifts(2319))
    req, later = requests[2:4]
    clean = Candidate(
        id="clean", cleaning_priority=CleaningPriority(unit_id="U0", start_min=30, end_min=150)
    )
    now = req.origin.at
    db = tmp_path / "local.sqlite"
    body = {**req.model_dump(mode="json"), "generate_plans": False, "plans": [clean.model_dump()]}
    with TestClient(create_app(clock=lambda: now, latent_database=db)) as c:
        archive = post(c, ENDPOINT, body)
        frames = observed_frames(req, realized(req, clean, 81))
        now += timedelta(hours=4)
        legacy = {
            "forecast_id": archive["forecast_id"],
            "available_at": now.isoformat(),
            "executed": ForecastRequest(origin=req.origin).model_dump(mode="json"),
            "trajectory": [
                {u: [v[k] for k in TARGETS] for u, v in f["wards"].items()} for f in frames
            ],
        }
        ambiguous = c.post(OUTCOME, json=legacy)
        assert ambiguous.status_code == 422 and "Ambiguous" in ambiguous.text
        label = {
            "hospital_id": req.origin.hospital_id,
            "forecast_id": archive["forecast_id"],
            "executed_plan_id": clean.id,
            "frames": frames,
            "available_at": now.isoformat(),
            "bundle_id": archive["bundle_id"],
        }
        wrong = c.post(OUTCOME, json={**label, "bundle_id": "0" * 64})
        assert wrong.status_code == 422
        received = post(c, OUTCOME, label)
        assert received["issued_model_version"] == 0 and not received["graph_updated"]
        assert received["intervals_updated"] and received["executed_arm"] == clean.id
        assert received["bundle_id"] == archive["bundle_id"]
        assert post(c, OUTCOME, label) == received
        now = later.origin.at
        future = post(
            c, ENDPOINT, {**later.model_dump(mode="json"), "generate_plans": False, "plans": []}
        )
        assert future["model_version"] == archive["model_version"]
        assert future["graph_sha256"] == archive["graph_sha256"]
        assert future["heads_sha256"] == archive["heads_sha256"]
        assert future["calibration_sha256"] != archive["calibration_sha256"]
        assert future["bundle_id"] != archive["bundle_id"]
        assert c.get(ENDPOINT + "/" + archive["forecast_id"]).json() == archive
    with sqlite3.connect(db) as conn:
        for item in (archive, future):
            (raw,) = conn.execute(
                "SELECT content FROM scenario_artifacts WHERE sha=?", (item["calibration_sha256"],)
            ).fetchone()
            assert hashlib.sha256(raw).hexdigest() == item["calibration_sha256"]
            assert len(json.loads(raw)["residuals"]) == (0 if item is archive else 1)
