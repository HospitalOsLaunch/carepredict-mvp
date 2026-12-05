from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_latent_shift_plan import example

from hospitalos.latent_world.guard_archive import comparison, recent
from hospitalos.latent_world.guard_comparison import LIMIT, compare, menu, signal
from hospitalos.latent_world.learning import WorldArchive
from hospitalos.latent_world.scenarios import explore, heads
from scripts.latent_bed_turnover_benchmark import graph
from scripts.latent_bed_turnover_data import redate
from scripts.latent_flow_benchmark import make_requests
from scripts.selection_data import origin
from services.api.hybrid_app import create_app
from services.api.site_access import permitted

API = "/hybrid/latent/comparisons/"
ISSUE = "/hybrid/latent/scenarios"
HALF = timedelta(minutes=30)


def test_archive_is_pinned_read_only_and_scoped(tmp_path: Path) -> None:
    req = example()
    db = tmp_path / "archive"
    with TestClient(create_app(clock=lambda: req.origin.at, latent_database=db)) as client:
        assert client.get(API + "unknown").status_code == 404
        result = client.post(ISSUE + "/replay", json=req.model_dump(mode="json")).json()
        fid = result["forecast_id"]
        assert comparison(WorldArchive(db), fid, hospital="another-site") is None
        with closing(sqlite3.connect(db)) as conn:
            before = list(conn.iterdump())
            response = client.get(API + fid)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            data = response.json()
            assert data["comparison_only"] and data["restricted"] and not data["followable"]
            assert len(data["options"]) == 2 and not data["previous"]
            assert data["signal"]["level"] == "missing"
            assert client.get(API + fid + "?follow=true").status_code == 422
            assert client.get(API + fid).json() == data
            assert list(conn.iterdump()) == before
            conn.execute(
                "UPDATE scenario_artifacts SET content=? WHERE sha=?",
                (b"bad", result["graph_sha256"]),
            )
            conn.commit()
            assert client.get(API + fid).status_code == 503
    for role in ("reader", "operator"):
        assert permitted(role, "GET", API + "{forecast_id}")
    assert not permitted("integration", "GET", API + "{forecast_id}")
    assert not permitted("operator", "POST", API + "{forecast_id}")


def test_follow_only_advances_with_matching_uncontested_live_issue(tmp_path: Path) -> None:
    req = make_requests(181, 1, 87)[0].model_copy(update={"samples": 8, "generate_plans": True})
    clock = req.origin.at
    with TestClient(
        create_app(clock=lambda: clock, latent_database=tmp_path / "archive")
    ) as client:
        first = client.post(ISSUE, json=req.model_dump(mode="json")).json()["forecast_id"]
        world = WorldArchive(tmp_path / "archive")
        assert recent(world, req.origin.hospital_id)[0]["forecast_id"] == first
        assert recent(world, "another-site") == []
        url = API + first + "?follow=true&known=" + first
        assert client.get(url).json() == {"unchanged": True, "forecast_id": first}
        clock += HALF
        raw = redate(req.model_dump(), HALF)
        uid = req.origin.wards[0].id
        raw["origin"]["history"][-1]["wards"][uid]["waiting"] += 100
        updated = type(req).model_validate(raw)
        packet = updated.model_dump(mode="json")
        second = client.post(ISSUE, json=packet).json()["forecast_id"]
        client.post(ISSUE + "/replay", json=packet).raise_for_status()
        point = client.get(url).json()
        assert point["forecast_id"] == second and point["previous"][0]["id"] == first
        assert point["signal"]["level"] == "watch"
        assert point["units"][0]["waiting"] == updated.origin.history[-1].wards[uid].waiting
        assert client.get(API + first).json()["signal"]["level"] == "missing"
        packet["origin"]["history"][-1]["wards"][uid]["waiting"] += 1
        client.post(ISSUE, json=packet).raise_for_status()
        assert client.get(url).status_code == 422
        assert recent(world, req.origin.hospital_id) == []


def test_repeat_needs_same_unit_direction_consecutive_and_timely() -> None:
    req = make_requests(181, 1, 87)[0]
    at = req.origin.observed_at

    def prior(tick: int) -> dict[str, Any]:
        t = at - tick * HALF
        return {
            "unit_ids": [w.id for w in req.origin.wards],
            "hospital_id": req.origin.hospital_id,
            "horizon_hours": req.horizon_hours,
            "observed_at": (t - HALF).isoformat(),
            "issued_at": (t - HALF).isoformat(),
            "target_times": [t.isoformat()],
            "plans": [
                {
                    "id": "no_op",
                    "lower90": [[[9999] for _ in req.origin.wards]],
                    "upper90": [[[10000] for _ in req.origin.wards]],
                }
            ],
        }

    a, b = prior(0), prior(1)
    assert signal(req, [a, b])["level"] == "repeat"
    assert signal(req, [a, prior(2)])["level"] == "watch"
    assert signal(req, [dict(a, hospital_id="other"), b])["level"] == "missing"
    assert signal(req, [dict(a, issued_at=at.isoformat()), b])["level"] == "missing"
    assert (
        signal(req, [dict(a, target_times=[(at + timedelta(minutes=6)).isoformat()])])["level"]
        == "missing"
    )


def test_paired_menu_reproduces_reference_and_keeps_local_costs_visible() -> None:
    req = origin(13100, 0).model_copy(update={"generate_plans": True, "samples": 8})
    model, weights = graph(), heads()
    result = explore(req, model, 0, weights)
    result.update(mode="replay", issued_at=req.origin.at.isoformat(), forecast_id="fixture")
    choices = menu(req, result)
    assert len(set(choices)) == len(choices) <= LIMIT
    assert any(c.controls.moves and c.dispatch and c.controls.cleaning_priority for c in choices)
    for c in choices:
        req.check_plan(c.controls.moves)
    data = compare(req, result, model, weights, [])
    assert data["verification_seed"] != req.seed
    assert any(
        any(u["requires_review"] for u in row["base"]["units"].values()) for row in data["options"]
    )
    for row in data["options"]:
        if row["id"] == 0:
            assert row["base"]["interval"] == [0, 0]
        if row["id"] == data["engine"]:
            assert row["engine"]["interval"] == [0, 0]
        for effect in [row["base"], row["engine"]]:
            assert sum(
                u["expected_added_patient_minutes"] for u in effect["units"].values()
            ) == pytest.approx(effect["minutes"])
    result["issued_at"] = (req.origin.at + timedelta(seconds=1)).isoformat()
    assert all(t > req.origin.at for o in menu(req, result) for t in req.control_starts(o.controls))
