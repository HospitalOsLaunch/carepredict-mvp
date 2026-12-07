from __future__ import annotations

import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_latent_shift_plan import example

from hospitalos.latent_world import scenarios
from hospitalos.latent_world.guard_archive import comparison, recent
from hospitalos.latent_world.guard_comparison import LIMIT, compare, effects, menu, signal, waits
from hospitalos.latent_world.learning import WorldArchive
from hospitalos.latent_world.risk_bounds import upper_bound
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
            assert data["qualification_scope"] == {
                "comparison": "single_bulletin",
                "policy": "not_qualified",
            }
            assert len(data["options"]) == 2 and not data["previous"]
            # The engine maintains, so both reference tabs show the same contrasts.
            assert data["engine"] == 0
            assert data["risk_scope"] == {
                "scope": "single_bulletin",
                "method": "clopper_pearson_bonferroni",
                "confidence_level": 0.95,
                "comparisons": len(req.origin.wards),
            }
            for row in data["options"]:
                assert row["base"] == row["engine"]
                for u in row["base"]["units"].values():
                    assert u["risk"]["samples"] == data["samples"]
                    assert (u["risk"]["qualification"] == "structural_zero") == (row["id"] == 0)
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
        raw["samples"] = 16
        updated = type(req).model_validate(raw)
        packet = updated.model_dump(mode="json")
        second = client.post(ISSUE, json=packet).json()["forecast_id"]
        client.post(ISSUE + "/replay", json=packet).raise_for_status()
        point = client.get(url).json()
        assert point["forecast_id"] == second and point["previous"][0]["id"] == first
        assert point["signal"]["level"] == "watch"
        assert point["options"][0]["base"]["units"][uid]["risk"]["samples"] == 16
        previous = client.get(API + first).json()
        assert previous["options"][0]["base"]["units"][uid]["risk"]["samples"] == 8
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
    before = deepcopy(result)
    data = compare(req, result, model, weights, [])
    assert result == before
    # Recompute H4-17 outputs from the same physical draws without any diagnostics.
    check = waits(
        req.model_copy(update={"seed": data["verification_seed"]}), model, weights, choices
    )
    m = len(req.origin.wards) * (len(choices) - 1) * len({0, data["engine"]})
    assert data["risk_scope"]["comparisons"] == m
    for row in data["options"]:
        i = row["id"]
        for name, j in (("base", 0), ("engine", data["engine"])):
            delta = check[i] - check[j]
            original = deepcopy(row[name])
            for col, w in enumerate(req.origin.wards):
                effect = original["units"][w.id]
                risk = effect.pop("risk")
                limit = req.thresholds[w.id].max_added_wait_patient_minutes
                k = int(np.count_nonzero(delta[:, col] > limit))
                assert risk["exceedances"] == k
                assert effect["probability_above_limit"] == k / req.samples
                assert risk["upper_probability_bound"] == (
                    0.0 if i == j else upper_bound(k, req.samples, 0.05 / m)
                )
            assert original == effects(req, delta)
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


def test_bound_does_not_qualify_mean_or_change_historical_alerts() -> None:
    req = example()
    u, v = (w.id for w in req.origin.wards)
    thresholds = {
        unit: old.model_copy(
            update={
                "max_added_wait_patient_minutes": 60.0,
                "max_wait_exceedance_probability": 0.2 if unit == u else 0.05,
            }
        )
        for unit, old in req.thresholds.items()
    }
    req = req.model_copy(update={"thresholds": thresholds, "samples": 64})
    delta = np.full((64, 2), 60.0)
    delta[0, 0] = 120.0
    units = effects(req, delta, comparisons=2)["units"]
    assert units[u]["risk"]["qualification"] == "within_bound"
    assert units[u]["risk"]["exceedances"] == 1
    assert units[u]["risk"]["mean_above_limit"] and units[u]["requires_review"]
    # Exactly at the limit is not a breach, but two comparisons require more evidence.
    assert units[v]["risk"]["qualification"] == "insufficient_evidence"
    assert not units[v]["requires_review"] and not units[v]["risk"]["mean_above_limit"]
    assert units[v]["risk"]["exceedances"] == 0
    with pytest.raises(ValueError, match="Invalid paired"):
        effects(req, delta, comparisons=2, same_plan=True)
    with pytest.raises(ValueError, match="Invalid paired"):
        effects(req, delta[:-1], comparisons=2)
    delta[0, 0] = np.nan
    with pytest.raises(ValueError, match="Invalid paired"):
        effects(req, delta, comparisons=2)


def test_both_references_count_before_filtering_and_seed_cannot_be_reused() -> None:
    req = example()
    model, weights = graph(), heads()
    result = explore(req, model, 0, weights)
    result.update(
        mode="replay",
        issued_at=req.origin.at.isoformat(),
        forecast_id="fixture",
        selected_plan="shift-change",
    )
    data = compare(req, result, model, weights, [])
    assert data["engine"] != 0
    assert data["risk_scope"]["comparisons"] == 2 * len(req.origin.wards)
    # A second tab cannot shrink the family to one reference after the check.
    for row in data["options"]:
        direction = "base" if row["id"] else "engine"
        for effect in row[direction]["units"].values():
            r = effect["risk"]
            assert r["upper_probability_bound"] == upper_bound(
                r["exceedances"], req.samples, 0.05 / data["risk_scope"]["comparisons"]
            )
    result["plans"][1]["verification"]["seed"] = data["verification_seed"]
    unavailable = compare(req, result, model, weights, [])
    assert unavailable.pop("risk_unavailable") == "reused_verification_seed"
    del data["risk_scope"]
    for row in data["options"]:
        for name in ("base", "engine"):
            for effect in row[name]["units"].values():
                del effect["risk"]
    assert unavailable == data


def test_shared_resource_paths_do_not_pool_simulated_futures() -> None:
    # A regression check for sample isolation, not a proof of pseudorandom independence.
    req = origin(13100, 0).model_copy(update={"samples": 8})
    model, weights = graph(), heads()
    tape = scenarios.common_tape(req, weights)
    assert req.shared_resources and req.bed_turnover and tape.census.handoffs
    baseline = scenarios.simulate(req, model, (), weights, tape)
    # Perturb arrivals, workloads and transport readiness in one future only.
    tape.inflow[:, 0] += 5
    tape.noise[:, 0] += 10
    for handoff in tape.census.handoffs.values():
        handoff[0] += 180
    changed = scenarios.simulate(req, model, (), weights, tape)
    assert not np.array_equal(changed[:, 0], baseline[:, 0])
    np.testing.assert_array_equal(changed[:, 1:], baseline[:, 1:])
