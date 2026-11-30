from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import remaining_quantile
from scripts.latent_flow_benchmark import make_requests
from services.api.hybrid_app import create_app


def test_scenarios_react_to_inputs_and_preserve_physical_trajectories(tmp_path: Path) -> None:
    req = make_requests(177, 1, 76)[0]
    data = req.model_dump(mode="json")
    with TestClient(
        create_app(latent_database=tmp_path / "db", clock=lambda: req.origin.at)
    ) as client:

        def post(body: dict[str, Any]) -> dict[str, Any]:
            r = client.post("/hybrid/latent/scenarios", json=body)
            assert r.status_code == 200, r.text
            parsed: dict[str, Any] = r.json()
            return parsed

        r = post(data)
        assert r == post(data)
        shuffled = deepcopy(data)
        shuffled["origin"]["wards"].reverse()
        shuffled["origin"]["edges"].reverse()
        assert post(shuffled) == r
        assert (
            r["selected_plan"]
            == min(
                (p for p in r["plans"] if p["available_to_recommend"]),
                key=lambda p: p["expected_wait_patient_minutes"],
            )["id"]
        )
        for p in r["plans"]:
            mass = np.asarray(p["first_incident_mass"])
            assert np.isclose(mass.sum() + p["no_new_incident_probability"], 1)
            for traj in np.array(p["examples"]):
                last_q = np.array(
                    [req.origin.history[-1].wards[w.id].waiting for w in req.origin.wards]
                )
                last_o = np.array(
                    [req.origin.history[-1].wards[w.id].occupied for w in req.origin.wards]
                )
                for step in traj:
                    q, o, work, arrived, admitted, left = step.T
                    np.testing.assert_equal(q, last_q + arrived - admitted)
                    np.testing.assert_equal(o, last_o + admitted - left)
                    assert (step >= 0).all() and (o <= [w.beds for w in req.origin.wards]).all()
                    last_q, last_o = q, o
            np.testing.assert_equal(
                np.array(p["examples"])[..., 3], np.array(r["plans"][0]["examples"])[..., 3]
            )
        assert any(p["examples"] != r["plans"][0]["examples"] for p in r["plans"][1:])
        uid = req.origin.wards[0].id
        for signal in ("programmed_activity", "weather_anomaly", "gathering_activity"):
            b = deepcopy(data)
            b["context"][uid][signal] = [3.0] * 8
            assert post(b)["arrival_expectations"][0][0] > r["arrival_expectations"][0][0]
        b = deepcopy(data)
        b["origin"]["history"][-1]["wards"][uid]["waiting"] += 10
        assert (
            post(b)["plans"][0]["expected_wait_patient_minutes"]
            > r["plans"][0]["expected_wait_patient_minutes"]
        )
        b = deepcopy(data)
        b["context"][uid]["issued_at"] = (req.origin.at + timedelta(minutes=1)).isoformat()
        assert client.post("/hybrid/latent/scenarios", json=b).status_code == 422
        b = deepcopy(data)
        b["stays"].pop()
        with pytest.raises(ValidationError):
            ScenarioRequest.model_validate(b)
        for s in r["stays"]:
            assert s["total_p10_p50_p90_hours"][1] == pytest.approx(
                s["elapsed_hours"] + s["remaining_p10_p50_p90_hours"][1]
            )
            assert (
                0
                <= s["remaining_interval80_hours"][0]
                <= s["remaining_p10_p50_p90_hours"][1]
                <= s["remaining_interval80_hours"][1]
            )


def test_survival_residual_conditions_on_elapsed_time() -> None:
    assert float(remaining_quantile(0, 24, 1, 0.5)) == pytest.approx(24 * np.log(2))
    assert float(remaining_quantile(36, 24, 1, 0.5)) == pytest.approx(24 * np.log(2))
    assert 0 < float(remaining_quantile(36, 24, 2, 0.5)) < float(remaining_quantile(0, 24, 2, 0.5))


def test_generates_multistep_options_and_skips_infeasible_donors(tmp_path: Path) -> None:
    req = make_requests(173, 1, 86)[0]
    at = req.origin.at
    with TestClient(create_app(latent_database=tmp_path / "db", clock=lambda: at)) as client:
        payload = req.model_dump(mode="json")
        payload.update(plans=[], generate_plans=True)
        base = client.post("/hybrid/latent/scenarios", json=payload)
        assert base.status_code == 200, base.text
        options = base.json()["plans"]
        assert any(len(p["moves"]) == 2 for p in options)
        for w in req.origin.wards:
            payload["thresholds"][w.id]["minimum_nurses"] = w.nurses + 2
        # Minimum above the initial roster prevents worsening the donor's existing deficit.
        floor = client.post("/hybrid/latent/scenarios", json=payload)
        assert floor.status_code == 200, floor.text
        assert floor.json()["selected_plan"] == "no_op"
        assert len(floor.json()["plans"]) == 1
