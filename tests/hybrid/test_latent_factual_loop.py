from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.contract import ForecastRequest
from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from scripts.evaluate_latent_factual_decisions import booked_case
from scripts.evaluate_latent_issued_plans import ENDPOINT
from scripts.latent_bed_turnover_data import eight_hours, realized, shifts
from scripts.replay_latent_shifts import score
from services.api.hybrid_app import create_app

OUTCOME = "/hybrid/latent/outcome"


def packet(req: ScenarioRequest) -> dict[str, Any]:
    return {**req.model_dump(mode="json"), "generate_plans": False, "plans": [], "samples": 8}


def receipt(req: ScenarioRequest, fid: str, actual: str = "no_op") -> dict[str, Any]:
    frames = []
    plan = Candidate(id=actual, departure_offer_ids=("transport",)) if actual == "earlier" else None
    for i, row in enumerate(realized(req, plan, 512)):
        at = req.origin.at + timedelta(minutes=30 * (i + 1))
        frames.append(
            {
                "at": at.isoformat(),
                "available_at": at.isoformat(),
                "wards": {
                    w.id: {
                        "waiting": int(v[0]),
                        "occupied": int(v[1]),
                        "nursing_backlog_minutes": float(v[2]),
                    }
                    for w, v in zip(req.origin.wards, row, strict=True)
                },
            }
        )
    return {
        "forecast_id": fid,
        "hospital_id": req.origin.hospital_id,
        "executed_plan_id": actual,
        "available_at": frames[-1]["available_at"],
        "frames": frames,
    }


def test_live_scenario_feedback_is_atomic_prospective_and_separate_from_replay(
    tmp_path: Path,
) -> None:
    req, nxt, *rest = shifts(2891)
    now = req.origin.at
    db = tmp_path / "state"
    with TestClient(create_app(clock=lambda: now, latent_database=db)) as c:
        body = packet(req)
        sealed = c.post(ENDPOINT, json=body).json()
        fid = sealed["forecast_id"]
        replay = c.post(ENDPOINT + "/replay", json=body).json()
        direct = c.post(
            "/hybrid/latent/forecast",
            json=ForecastRequest(origin=req.origin).model_dump(mode="json"),
        ).json()
        label = receipt(req, fid)
        assert c.post(OUTCOME, json=label).status_code == 422
        now += timedelta(hours=4)
        for edit in (
            {"forecast_id": replay["forecast_id"]},
            {"hospital_id": "different"},
            {"executed_plan_id": "unissued"},
            {"frames": label["frames"][:-1]},
            {"available_at": (now + timedelta(minutes=1)).isoformat()},
        ):
            assert c.post(OUTCOME, json={**label, **edit}).status_code == 422
        bad = deepcopy(label)
        del bad["frames"][0]["wards"]["U0"]
        assert c.post(OUTCOME, json=bad).status_code == 422
        with ThreadPoolExecutor(2) as pool:
            returned = list(pool.map(lambda _: c.post(OUTCOME, json=label), range(2)))
        assert all(v.status_code == 200 for v in returned)
        assert returned[0].json() == returned[1].json()
        saved = returned[0].json()
        assert saved["graph_updated"] and saved["intervals_updated"] and saved["model_version"] == 1
        values = [
            {u: list(r.values()) for u, r in frame["wards"].items()} for frame in label["frames"]
        ]
        assert (
            c.post(
                OUTCOME,
                json={
                    "forecast_id": direct["forecast_id"],
                    "available_at": label["available_at"],
                    "executed": {"origin": req.origin.model_dump(mode="json")},
                    "trajectory": values,
                },
            ).status_code
            == 422
        )
        assert c.get(f"{ENDPOINT}/{fid}").json() == sealed
        assert c.get(f"{ENDPOINT}/{fid}/outcome").json() == saved
    now = nxt.origin.at
    with TestClient(create_app(clock=lambda: now, latent_database=db)) as c:
        updated = c.post(ENDPOINT, json=packet(nxt)).json()
        assert (
            updated["model_version"] == 1
            and updated["interval_source"] == "local_factual_residuals"
        )
        assert updated["plans"][0]["calibration_origins_by_lead"] == [1] * 8
        other = packet(nxt)
        other["origin"]["hospital_id"] = "another-site"
        assert c.post(ENDPOINT, json=other).json()["interval_source"] == "scenario_draws"
        assert (
            c.post(ENDPOINT + "/replay", json=packet(nxt)).json()["interval_source"]
            == "scenario_draws"
        )
        assert c.post(OUTCOME, json=label).json() == saved


def test_legacy_archive_id_and_measured_partial_exposure(tmp_path: Path) -> None:
    for i, req in enumerate(list(shifts(2876))[:2]):
        clock_times = iter((req.origin.at, req.origin.at, req.origin.at + timedelta(hours=4)))
        with TestClient(
            create_app(latent_database=tmp_path / f"db{i}", clock=clock_times.__next__)
        ) as c:
            archive = c.post(ENDPOINT, json=packet(req)).json()
            label = receipt(req, archive["forecast_id"])
            if i == 0:
                values = [
                    {
                        u: [r["waiting"], r["occupied"], r["nursing_backlog_minutes"]]
                        for u, r in f["wards"].items()
                    }
                    for f in label["frames"]
                ]
                body = {
                    "forecast_id": archive["forecast_id"],
                    "executed": {"origin": req.origin.model_dump(mode="json")},
                    "trajectory": values,
                    "available_at": label["available_at"],
                }
            else:
                body = dict(label)
                del body["executed_plan_id"]
                edge = req.origin.edges[0]
                body["executed_exposure"] = {
                    "moves": [
                        {
                            "source": edge.source,
                            "target": edge.target,
                            "start_min": 70.0,
                            "end_min": 85.0,
                            "fte": 0.1,
                        }
                    ]
                }
            r = c.post(OUTCOME, json=body)
            assert r.status_code == 200, r.text
            assert r.json()["graph_updated"] and r.json()["intervals_updated"] == (i == 0)


def test_h8_actual_arm_support_clock_and_nonoverlapping_cohort(tmp_path: Path) -> None:
    base = next(shifts(2899))
    req = booked_case(base, "transport")
    at = req.origin.at
    now = at + timedelta(minutes=7)
    body = packet(req)
    body["plans"] = [{"id": "earlier", "departure_offer_ids": ["transport"]}]
    with TestClient(create_app(latent_database=tmp_path / "h8", clock=lambda: now)) as c:
        answer = c.post(ENDPOINT, json=body)
        assert answer.status_code == 200, answer.text
        archive = answer.json()
        effective = ScenarioRequest.model_validate(
            {**body, "origin": {**body["origin"], "at": now}}
        )
        # The independent measurement starts at the decision, after a seven-minute intake delay.
        reference = receipt(req, archive["forecast_id"], "earlier")
        for f in reference["frames"]:
            f["at"] = f["available_at"] = (
                datetime.fromisoformat(f["at"]) + timedelta(minutes=7)
            ).isoformat()
        reference["available_at"] = reference["frames"][-1]["available_at"]
        now += timedelta(hours=8)
        rejected = {**reference, "frames": reference["frames"][:8]}
        assert c.post(OUTCOME, json=rejected).status_code == 422
        valid = c.post(OUTCOME, json=reference)
        assert valid.status_code == 200, valid.text
        assert valid.json()["intervals_updated"] and valid.json()["graph_updated"]
        assert valid.json()["graph_through_lead"] == 8  # The transport is accepted after H4.
        assert valid.json()["horizon_hours"] == 8
        truth = {
            "hospital_id": req.origin.hospital_id,
            "origin_at": effective.origin.at.isoformat(),
            "frames": reference["frames"],
            "executed_plan_id": "earlier",
            "new_action_during_followup": True,
        }
        result = score([archive], [truth])
        assert result["scored"] == 1 and result["counts"]["matched_executed_arm"] == 1
        shifted = {
            "hospital_id": req.origin.hospital_id,
            "origin_at": (effective.origin.at + timedelta(hours=4)).isoformat(),
            "issued_at": (effective.origin.at + timedelta(hours=4)).isoformat(),
            "target_times": archive["target_times"][8:],
        }
        assert score([shifted, archive], [truth])["selected"] == 1
        with pytest.raises(ValueError, match="Unmatched"):
            score([archive], [{**truth, "frames": truth["frames"][:8]}])
        h4 = {
            **shifted,
            "origin_at": truth["origin_at"],
            "issued_at": archive["delivered_at"],
            "target_times": archive["target_times"][:8],
        }
        assert score([h4, archive], [truth])["matched_truth"] == 1


def test_reserved_departures_need_a_known_stay_and_two_available_resources(tmp_path: Path) -> None:
    base = next(shifts(2870))
    req = booked_case(base, "smr")
    body = packet(req)
    b = body["departure_bookings"][0]
    for edit in (
        {"stay_id": "not-in-census"},
        {"ready_at": (req.origin.at + timedelta(minutes=1)).isoformat()},
        {
            "offers": [
                {
                    **b["offers"][0],
                    "available_at": (req.origin.at + timedelta(minutes=2)).isoformat(),
                }
            ]
        },
    ):
        with pytest.raises(ValidationError):
            ScenarioRequest.model_validate({**body, "departure_bookings": [{**b, **edit}]})
    body["plans"] = [{"id": key, "departure_offer_ids": [key]} for key in ("smr", "transport")]
    with TestClient(
        create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "offers")
    ) as c:
        archive = c.post(ENDPOINT, json=body).json()
        plans = {p["id"]: np.asarray(p["mean"]) for p in archive["plans"]}
        np.testing.assert_array_equal(plans["transport"], plans["no_op"])
        np.testing.assert_array_equal(plans["smr"][:8], plans["no_op"][:8])
        assert np.any(plans["smr"][8:, :, 5] != plans["no_op"][8:, :, 5])
        assert np.all(
            plans["smr"][:, :, 1] + plans["smr"][:, :, 6] + plans["smr"][:, :, 7]
            == np.array([w.beds for w in req.origin.wards])
        )
        late = iter((req.origin.at, req.origin.at + timedelta(minutes=256)))
        with TestClient(
            create_app(clock=late.__next__, latent_database=tmp_path / "late")
        ) as delivery:
            saved = delivery.post(ENDPOINT, json=body).json()
            assert not next(p for p in saved["plans"] if p["id"] == "smr")["executable_at_issue"]


def test_verified_menu_rechecks_each_shortlisted_unit_and_net_gain(tmp_path: Path) -> None:
    req = next(shifts(2885))
    body = {**packet(req), "generate_plans": True, "planning_policy": "verified_short_actions"}
    with TestClient(
        create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "guard")
    ) as c:
        archive = c.post(ENDPOINT, json=body).json()
    assert any("-short-" in p["id"] for p in archive["plans"])
    assert any("verification" in p for p in archive["plans"])
    for p in archive["plans"]:
        if p["available_to_recommend"] and p["gain_vs_no_op"] > 0:
            assert not any(
                v["requires_review"] for v in p["verification"]["unit_wait_effects"].values()
            )
            assert (
                p["verification"]["seed"] != archive["seed"]
                and p["verification"]["gain_lower_95"] > 0
            )


def test_h8_graph_accepts_completed_factual_trajectory(tmp_path: Path) -> None:
    req = eight_hours(next(shifts(2831)))
    now = req.origin.at
    with TestClient(create_app(clock=lambda: now, latent_database=tmp_path / "graph8")) as c:
        archive = c.post(ENDPOINT, json=packet(req)).json()
        now += timedelta(hours=8)
        received = c.post(OUTCOME, json=receipt(req, archive["forecast_id"]))
        assert received.status_code == 200, received.text
        assert received.json()["model_version"] == 2 and received.json()["graph_updated"]
        assert received.json()["graph_through_lead"] == 16


@pytest.mark.parametrize("long_first", [False, True])
def test_mixed_horizon_receipts_train_each_half_hour_once(tmp_path: Path, long_first: bool) -> None:
    short = next(shifts(2897))
    long = eight_hours(short)
    now = short.origin.at
    with TestClient(create_app(clock=lambda: now, latent_database=tmp_path / "mixed")) as c:
        a = c.post(ENDPOINT, json=packet(short)).json()
        b = c.post(ENDPOINT, json=packet(long)).json()
        full = receipt(long, b["forecast_id"])
        half = {
            **full,
            "forecast_id": a["forecast_id"],
            "frames": full["frames"][:8],
            "available_at": full["frames"][7]["available_at"],
        }
        now += timedelta(hours=8)
        first, second = (full, half) if long_first else (half, full)
        r = c.post(OUTCOME, json=first)
        assert r.status_code == 200, r.text
        assert r.json()["new_half_hours"] == (16 if long_first else 8)
        inconsistent = deepcopy(second)
        inconsistent["frames"][0]["wards"]["U0"]["waiting"] += 1
        assert c.post(OUTCOME, json=inconsistent).status_code == 422
        r = c.post(OUTCOME, json=second)
        assert r.status_code == 200, r.text
        assert r.json()["new_half_hours"] == (0 if long_first else 8)
        assert r.json()["graph_updated"] is (not long_first)
        assert r.json()["intervals_updated"] is (not long_first)
        assert c.post(OUTCOME, json=second).json() == r.json()
        # Use a later guard: both leads have exactly one residual per origin.
        follow = eight_hours(list(shifts(2897))[2])
        now = follow.origin.at
        archive = c.post(ENDPOINT, json=packet(follow)).json()
        assert archive["plans"][0]["calibration_origins_by_lead"] == [1] * 16


@pytest.mark.parametrize("long_first", [False, True])
def test_shared_followup_matches_inherited_and_declared_cleaning_by_exposure(
    tmp_path: Path, long_first: bool
) -> None:
    short = next(shifts(2897))
    long = eight_hours(short)
    at = short.origin.at
    now = at
    carried = {
        "unit_id": "U1",
        "start_at": at.isoformat(),
        "end_at": (at + timedelta(hours=2)).isoformat(),
        "available_at": at.isoformat(),
    }
    with TestClient(create_app(clock=lambda: now, latent_database=tmp_path / "cleaning")) as c:
        initial = packet(short)
        initial["bed_turnover"]["confirmed_priority"] = carried
        short_req = ScenarioRequest.model_validate(initial)
        short_id = c.post(ENDPOINT, json=initial).json()["forecast_id"]
        extra = packet(long)
        extra["plans"] = [
            {
                "id": "dispatch",
                "cleaning_priority": {
                    "unit_id": "U1",
                    "start_min": 0,
                    "end_min": 120,
                },
            }
        ]
        long_id = c.post(ENDPOINT, json=extra).json()["forecast_id"]
        bare_req = short if long_first else long
        bare_id = c.post(ENDPOINT, json=packet(bare_req)).json()["forecast_id"]
        # All reports attest the same measurements; only the dispatch record differs.
        full = receipt(long, long_id)
        full["executed_plan_id"] = "dispatch"
        first_four = receipt(short_req, short_id)
        first_four["frames"] = full["frames"][:8]
        early, later = (full, first_four) if long_first else (first_four, full)
        now = at + timedelta(hours=8)
        saved = c.post(OUTCOME, json=early)
        assert saved.status_code == 200, saved.text
        assert not saved.json()["graph_updated"]
        conflict = c.post(
            OUTCOME, json={**later, "forecast_id": bare_id, "executed_plan_id": "no_op"}
        )
        assert conflict.status_code == 422
        assert c.get(f"{ENDPOINT}/{bare_id}/outcome").json() is None
        extension = c.post(OUTCOME, json=later)
        assert extension.status_code == 200, extension.text
        assert not extension.json()["graph_updated"]
        assert extension.json()["new_half_hours"] == (0 if long_first else 8)


def test_interrupted_learning_rolls_back_and_receipt_survives_model_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from contextlib import closing

    from hospitalos.latent_world import learning

    req = next(shifts(2891))
    now = req.origin.at
    db = tmp_path / "state"
    with TestClient(create_app(clock=lambda: now, latent_database=db)) as client:
        fid = client.post(ENDPOINT, json=packet(req)).json()["forecast_id"]
        label = receipt(req, fid)
        now += timedelta(hours=4)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                "CREATE TRIGGER interrupt BEFORE INSERT ON factual_receipts "
                "BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"
            )
            failed = client.post(OUTCOME, json=label)
            assert failed.status_code == 503 and "simulated" not in failed.text
            for table in ("local_models", "previous_graphs", "factual_receipts", "factual_spans"):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
            conn.execute("DROP TRIGGER interrupt")
        saved = client.post(OUTCOME, json=label).json()
        assert saved["model_version"] == 1
        assert client.post(OUTCOME, json=label).json() == saved
    monkeypatch.setattr(learning, "__file__", str(tmp_path / "missing.py"))
    with TestClient(create_app(clock=lambda: now, latent_database=db)) as client:
        assert client.get(f"{ENDPOINT}/{fid}/outcome").json() == saved
