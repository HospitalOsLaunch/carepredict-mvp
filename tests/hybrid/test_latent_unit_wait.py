from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.scenario_contract import Thresholds
from hospitalos.latent_world.scenarios import select_plans, unit_wait_effects, wait_by_unit
from scripts.evaluate_latent_issued_plans import ENDPOINT, issued
from scripts.latent_bed_turnover_data import shifts
from services.api.hybrid_app import create_app


def test_paired_unit_wait_limits_apply_to_the_mean_and_the_tail() -> None:
    req = next(shifts(2143))
    u, v = (w.id for w in req.origin.wards)
    limits = req.thresholds[u]
    paths = np.zeros((2, 2, 2, 1))
    paths[:, 0, 0, 0] = [2, 4]
    initial = np.array([[[1.0], [0.0]], [[3.0], [0.0]]])
    np.testing.assert_array_equal(wait_by_unit(req, paths, initial), [[135, 0], [45, 0]])
    delta = np.array([[-60.0, 15], [60.0, 15]])
    default = unit_wait_effects(req, delta)
    assert default[u]["expected_added_patient_minutes"] == 0
    assert default[u]["probability_worse"] == 0.5 and default[u]["requires_review"]
    thresholds = {
        u: limits.model_copy(update={"max_wait_exceedance_probability": 0.5}),
        v: limits.model_copy(update={"max_added_wait_patient_minutes": 15.0}),
    }
    bounded = unit_wait_effects(req.model_copy(update={"thresholds": thresholds}), delta)
    assert not bounded[u]["requires_review"] and not bounded[v]["requires_review"]
    assert bounded[v]["probability_worse"] == 1 and bounded[v]["probability_above_limit"] == 0
    assert unit_wait_effects(req.model_copy(update={"thresholds": thresholds}), delta + 1)[u][
        "requires_review"
    ]
    for change in (
        {"max_added_wait_patient_minutes": -1},
        {"max_wait_exceedance_probability": 1.1},
    ):
        with pytest.raises(ValidationError):
            Thresholds.model_validate({**limits.model_dump(), **change})


def test_safe_active_fallback_and_ties() -> None:
    hold = {"id": "no_op", "expected_wait_patient_minutes": 100.0, "requires_unit_review": False}
    safe = {**hold, "id": "loan", "expected_wait_patient_minutes": 95.0}
    trade = {"id": "clean", "expected_wait_patient_minutes": 90.0, "requires_unit_review": True}
    assert select_plans([hold, trade, safe]) == ("loan", "clean")
    assert select_plans([hold, {**trade, "expected_wait_patient_minutes": 95.0}, safe]) == (
        "loan",
        None,
    )
    assert select_plans([hold, {**safe, "expected_wait_patient_minutes": 100.0}]) == ("no_op", None)
    assert select_plans([]) == ("no_op", None)


def test_live_review_case_and_site_declared_tolerances(tmp_path: Path) -> None:
    req = list(shifts(2319))[2]
    db = tmp_path / "guard.sqlite"
    strict = issued(req, db, True)
    plans = {p["id"]: p for p in strict["plans"]}
    review = plans[strict["review_plan_id"]]
    assert (
        strict["selected_plan"] == "no_op" and strict["recommendation_status"] == "review_required"
    )
    assert review["id"] == "auto-clean-0-30" and review["executable_at_issue"]
    assert not review["available_to_recommend"] and review["requires_unit_review"]
    assert review["unit_wait_effects"]["U0"]["expected_added_patient_minutes"] == -295.78125
    harm = review["unit_wait_effects"]["U1"]
    assert (
        harm["expected_added_patient_minutes"] == 275.625 and harm["probability_above_limit"] == 1
    )
    assert all(
        p["id"] != strict["review_plan_id"] for p in plans.values() if not p["executable_at_issue"]
    )

    # A declared tolerance changes routing, never the forecast or the original archive.
    local = dict(req.thresholds)
    local["U1"] = local["U1"].model_copy(
        update={"max_added_wait_patient_minutes": 300.0, "max_wait_exceedance_probability": 1.0}
    )
    relaxed = issued(req.model_copy(update={"thresholds": local}), db, True)
    assert relaxed["forecast_id"] != strict["forecast_id"]
    assert relaxed["selected_plan"] == review["id"] and relaxed["review_plan_id"] is None
    selected = next(p for p in relaxed["plans"] if p["id"] == relaxed["selected_plan"])
    assert selected["available_to_recommend"] and selected["mean"] == review["mean"]
    with TestClient(create_app(latent_database=db, clock=lambda: req.origin.at)) as client:
        assert client.get(f"{ENDPOINT}/{strict['forecast_id']}").json() == strict


def test_immediate_arbitration_expires_and_elapsed_archives_keep_no_proposal(
    tmp_path: Path,
) -> None:
    req = list(shifts(2319))[2]
    packet = req.model_dump(mode="json")
    packet.update(
        plans=[
            {
                "id": "now",
                "cleaning_priority": {
                    "unit_id": "U0",
                    "start_min": 0,
                    "end_min": 120,
                },
            }
        ],
        generate_plans=False,
    )
    for i, delay in enumerate((timedelta(seconds=1), timedelta(hours=4))):
        at = req.origin.at
        clock = iter((at, at + delay))
        with TestClient(
            create_app(latent_database=tmp_path / f"db{i}", clock=clock.__next__)
        ) as client:
            result = client.post(ENDPOINT, json=packet)
            assert result.status_code == 200
            read = result.json()
        proposal = next(p for p in read["plans"] if p["id"] == "now")
        assert not proposal["executable_at_issue"] and not proposal["available_to_recommend"]
        assert read["review_plan_id"] is None and read["selected_plan"] == "no_op"
        assert read["recommendation_status"] == ("ready" if i == 0 else "elapsed_horizon")
