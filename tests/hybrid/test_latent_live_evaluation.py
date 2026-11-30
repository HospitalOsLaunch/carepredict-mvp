from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from hospitalos.latent_world.calibration import residual_history
from hospitalos.latent_world.contract import ForecastRequest
from hospitalos.latent_world.learning import origin_family
from hospitalos.latent_world.scenario_contract import Candidate, CleaningPriority, ScenarioRequest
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


@pytest.mark.parametrize("late_offer", [False, True])
def test_overlapping_receipts_produce_identical_graph_and_risks(
    tmp_path: Path, late_offer: bool
) -> None:
    short, _, future, *_ = shifts(3641)
    long = booked_case(short, "smr")
    plan = Candidate(id="smr-later", departure_offer_ids=("smr",)) if late_offer else None
    frames = observed_frames(long, realized(long, plan, 692141))
    runs = []
    now = short.origin.at

    def clock() -> datetime:
        return now

    future = booked_case(future, "smr")
    for reverse in (False, True):
        now = short.origin.at
        with TestClient(create_app(clock=clock, latent_database=tmp_path / str(reverse))) as c:
            short_body = {
                **short.model_dump(mode="json"),
                "generate_plans": False,
                "plans": [],
                "departure_bookings": long.model_dump(mode="json")["departure_bookings"],
            }
            long_body = {
                **long.model_dump(mode="json"),
                "generate_plans": False,
                "plans": [] if plan is None else [plan.model_dump(mode="json")],
            }
            a4 = post(c, ENDPOINT, short_body)
            a8 = post(c, ENDPOINT, long_body)
            labels = []
            for a, rows, arm in (
                (a4, frames[:8], "no_op"),
                (a8, frames, plan.id if plan else "no_op"),
            ):
                labels.append(
                    {
                        "forecast_id": a["forecast_id"],
                        "bundle_id": a["bundle_id"],
                        "hospital_id": short.origin.hospital_id,
                        "frames": rows,
                        "executed_plan_id": arm,
                        "available_at": rows[-1]["available_at"],
                    }
                )
            now += timedelta(hours=8)
            if reverse:
                labels.reverse()
            for label in labels:
                result = post(c, OUTCOME, label)
                assert post(c, OUTCOME, label) == result
            now = future.origin.at
            issued = post(
                c,
                ENDPOINT,
                {**future.model_dump(mode="json"), "generate_plans": False, "plans": []},
            )
            assert issued["model_version"] == (1 if late_offer else 2)
            assert issued["plans"][0]["calibration_origins_by_lead"] == [1] * 16
            runs.append((issued["bundle_id"], issued["graph_sha256"], issued["plans"][0]))
    assert runs[0] == runs[1]


@pytest.mark.parametrize("historical", [False, True])
def test_disjoint_ward_scopes_survive_restart_and_old_ledgers(
    tmp_path: Path, historical: bool
) -> None:
    first = next(shifts(3800))
    source = first.model_dump_json()
    second = ScenarioRequest.model_validate_json(source.replace("U0", "U2").replace("U1", "U3"))
    partial = ScenarioRequest.model_validate_json(source.replace("U1", "U4"))
    assert {s.id for s in first.stays}.isdisjoint(s.id for s in second.stays)
    now = first.origin.at
    database = tmp_path / "scopes"
    labels = []
    with TestClient(create_app(clock=lambda: now, latent_database=database)) as c:
        for i, req in enumerate((first, second, partial)):
            a = post(
                c, ENDPOINT, {**req.model_dump(mode="json"), "generate_plans": False, "plans": []}
            )
            rows = observed_frames(req, realized(first, None, 80 + i))
            labels.append(
                {
                    "forecast_id": a["forecast_id"],
                    "bundle_id": a["bundle_id"],
                    "hospital_id": req.origin.hospital_id,
                    "frames": rows,
                    "executed_plan_id": "no_op",
                    "available_at": rows[-1]["available_at"],
                }
            )
        now += timedelta(hours=4)
        saved = post(c, OUTCOME, labels[0])
    if historical:
        # Migrate the fixture back to the schema and keys of the pre-scope ledger.
        key = origin_family(first.origin)
        with sqlite3.connect(database) as db:
            db.execute("DROP TABLE factual_scope_units")
            db.execute("UPDATE factual_receipts SET family=?", (key,))
            db.execute("UPDATE factual_spans SET family=?", (key,))
    with TestClient(create_app(clock=lambda: now, latent_database=database)) as c:
        next_receipt = post(c, OUTCOME, labels[1])
        assert next_receipt["model_version"] == 2 and next_receipt["new_half_hours"] == 8
        assert post(c, OUTCOME, labels[0]) == saved
        assert post(c, OUTCOME, labels[1]) == next_receipt
        overlap = c.post(OUTCOME, json=labels[2])
        assert overlap.status_code == 422 and "overlapping ward scopes" in overlap.text
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM factual_receipts").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM factual_scope_units").fetchone() == (4,)


def test_old_tail_residuals_are_joined_by_scope_and_availability() -> None:
    origin = next(shifts(3800)).origin
    with sqlite3.connect(":memory:") as db:
        db.execute(
            "CREATE TABLE factual_receipts(family TEXT, hospital_id TEXT, channel TEXT, "
            "received_at TEXT, errors TEXT)"
        )
        for key, lead, minutes, value in (("abc", 0, 0, 1.0), ("abc:16", 8, 1, 2.0)):
            data = {
                "context": [0, 0, 0],
                "first_lead": lead,
                "errors": np.full((8, 2, 3), value).tolist(),
            }
            db.execute(
                "INSERT INTO factual_receipts VALUES(?,?,?,?,?)",
                (
                    key,
                    origin.hospital_id,
                    "scenario",
                    (origin.at + timedelta(minutes=minutes)).isoformat(),
                    json.dumps(data),
                ),
            )
        (before,) = residual_history(db, origin, "scenario")
        assert before.shape == (8, 2, 3) and np.all(before == 1)
        (after,) = residual_history(
            db, origin.model_copy(update={"at": origin.at + timedelta(minutes=2)}), "scenario"
        )
        assert after.shape == (16, 2, 3)
        assert np.all(after[:8] == 1) and np.all(after[8:] == 2)


def test_old_h8_receipt_that_never_trained_does_not_consume_h4_graph_batch(tmp_path: Path) -> None:
    short = next(shifts(3641))
    long = booked_case(short, "smr")
    active = Candidate(id="smr-later", departure_offer_ids=("smr",))
    rows = observed_frames(long, realized(long, active, 692141))
    now = short.origin.at
    database = tmp_path / "old-h8"
    with TestClient(create_app(clock=lambda: now, latent_database=database)) as c:
        base = {"generate_plans": False, "plans": []}
        a4 = post(
            c,
            ENDPOINT,
            {
                **short.model_dump(mode="json"),
                **base,
                "departure_bookings": long.model_dump(mode="json")["departure_bookings"],
            },
        )
        a8 = post(
            c,
            ENDPOINT,
            {**long.model_dump(mode="json"), **base, "plans": [active.model_dump(mode="json")]},
        )
        now += timedelta(hours=8)
        label = {
            "hospital_id": short.origin.hospital_id,
            "forecast_id": a8["forecast_id"],
            "executed_plan_id": active.id,
            "frames": rows,
            "available_at": rows[-1]["available_at"],
        }
        old = post(c, OUTCOME, label)
    # The previous schema retained H8 measurements, but skipped the entire graph update.
    key = origin_family(short.origin)
    old.update(graph_updated=False, model_version=0)
    old.pop("graph_through_lead")
    with sqlite3.connect(database) as db:
        db.execute("DROP TABLE factual_scope_units")
        db.execute("DELETE FROM local_models")
        db.execute("DELETE FROM previous_graphs")
        db.execute("UPDATE factual_receipts SET family=?,result=?", (key, json.dumps(old)))
        db.execute("UPDATE factual_spans SET family=?", (key,))
    with TestClient(create_app(clock=lambda: now, latent_database=database)) as c:
        result = post(
            c,
            OUTCOME,
            {
                **label,
                "forecast_id": a4["forecast_id"],
                "executed_plan_id": "no_op",
                "frames": rows[:8],
                "available_at": rows[7]["available_at"],
            },
        )
        assert result["new_half_hours"] == 0 and result["graph_through_lead"] == 8
        assert result["graph_updated"] and result["model_version"] == 1
        assert not result["intervals_updated"]


def test_preledger_direct_receipt_does_not_block_another_service(tmp_path: Path) -> None:
    a = next(shifts(3800))
    b = ScenarioRequest.model_validate_json(
        a.model_dump_json().replace("U0", "U2").replace("U1", "U3")
    )
    now = a.origin.at
    db_path = tmp_path / "old-direct"
    labels = []
    with TestClient(create_app(clock=lambda: now, latent_database=db_path)) as c:
        for i, req in enumerate((a, b)):
            request = ForecastRequest(origin=req.origin).model_dump(mode="json")
            archive = post(c, "/hybrid/latent/forecast", request)
            frames = observed_frames(req, realized(a, None, 80 + i))
            labels.append(
                {
                    "forecast_id": archive["forecast_id"],
                    "executed": request,
                    "available_at": frames[-1]["available_at"],
                    "trajectory": [
                        {u: [r[k] for k in TARGETS] for u, r in f["wards"].items()} for f in frames
                    ],
                }
            )
        now += timedelta(hours=4)
        assert post(c, OUTCOME, labels[0])["model_version"] == 1
    with sqlite3.connect(db_path) as db:
        # A direct API store created before the generic factual ledger.
        db.execute("DROP TABLE factual_scope_units")
        db.execute("DELETE FROM factual_receipts")
        db.execute("DELETE FROM factual_spans")
        db.execute(
            "UPDATE issued SET family=? WHERE id=?",
            (origin_family(a.origin), labels[0]["forecast_id"]),
        )
    with TestClient(create_app(clock=lambda: now, latent_database=db_path)) as c:
        assert post(c, OUTCOME, labels[1])["model_version"] == 2
        assert post(c, OUTCOME, labels[0])["model_version"] == 2
