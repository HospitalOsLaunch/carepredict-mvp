import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.shift_plan import review_shift
from scripts.latent_bed_turnover_data import realized, shifts
from services.api.hybrid_app import create_app

ENDPOINT = "/hybrid/latent/scenarios"


def example() -> ScenarioRequest:
    fixture = Path(__file__).resolve().parents[2] / "web/src/fixtures/shift-plan-demo.json"
    return ScenarioRequest.model_validate(json.loads(fixture.read_text())["packet"])


def test_shift_replay_compares_the_recorded_plan_in_paired_worlds(tmp_path: Path) -> None:
    req = example()
    raw = req.model_dump(mode="json")
    p = req.shift_plan
    assert p and p.planned_unit_id
    at = req.origin.at
    generic = {
        **raw,
        "shift_plan": None,
        "plans": [
            {"id": unit, "cleaning_priority": p.priority(unit, at).model_dump(mode="json")}
            for unit in (p.planned_unit_id, p.alternative_unit_id)
        ],
    }
    with TestClient(create_app(clock=lambda: at, latent_database=tmp_path / "shift")) as client:

        def replay(packet: dict[str, Any]) -> dict[str, Any]:
            response = client.post(ENDPOINT + "/replay", json=packet)
            assert response.status_code == 200, response.text
            return dict(response.json())

        issued = replay(raw)
        arms = {a["id"]: a for a in issued["plans"]}
        conventional = {a["id"]: a for a in replay(generic)["plans"]}
        assert set(arms) == {"no_op", "shift-change"}
        assert arms["no_op"]["examples"] == conventional[p.planned_unit_id]["examples"]
        assert arms["shift-change"]["examples"] == conventional[p.alternative_unit_id]["examples"]
        assert arms["no_op"]["examples"] != conventional["no_op"]["examples"]
        for arm in arms.values():
            assert not arm["moves"] and not arm["departure_offers"]
            assert arm["cleaning_priority"]["start_min"] == 30
            np.testing.assert_array_equal(
                np.array(arm["examples"])[..., 3], np.array(arms["no_op"]["examples"])[..., 3]
            )
        assert issued["shift_plan"]["status"] == "keep_unit_limit"
        assert issued["shift_plan"]["rule_plan_id"] == "shift-change"
        assert not arms["shift-change"]["available_to_recommend"]
        assert issued["selected_plan"] == "no_op" and issued["review_plan_id"] is None
        swapped = deepcopy(raw)
        swapped["shift_plan"].update(
            planned_unit_id=p.alternative_unit_id, alternative_unit_id=p.planned_unit_id
        )
        reverse = replay(swapped)
        for condition in ("nominal", "delayed"):
            a = issued["shift_plan"][condition]
            b = reverse["shift_plan"][condition]
            assert a["gain_patient_minutes"] == pytest.approx(-b["gain_patient_minutes"])
            for u, e in a["unit_wait_effects"].items():
                assert e["expected_added_patient_minutes"] == pytest.approx(
                    -b["unit_wait_effects"][u]["expected_added_patient_minutes"]
                )
        # Repeating a priority already inherited from the morning plan adds no gain.
        identical = deepcopy(raw)
        identical["shift_plan"]["planned_unit_id"] = None
        identical["bed_turnover"]["confirmed_priority"] = {
            "unit_id": p.alternative_unit_id,
            "start_at": p.start_at.isoformat(),
            "end_at": p.end_at.isoformat(),
            "available_at": at.isoformat(),
        }
        same = replay(identical)
        assert same["shift_plan"]["nominal"]["gain_patient_minutes"] == 0
        assert same["shift_plan"]["status"] == "keep_unconfirmed"
        assert same["shift_plan"]["rule_plan_id"] == "no_op"
        assert client.get(f"{ENDPOINT}/{issued['forecast_id']}").json() == issued
        assert replay(raw) == issued and reverse["forecast_id"] != issued["forecast_id"]


def test_live_shift_is_sealed_before_results_and_keeps_absolute_appointments(
    tmp_path: Path,
) -> None:
    req = example()
    raw = req.model_dump(mode="json")
    p = req.shift_plan
    assert p and p.planned_unit_id
    at = req.origin.at
    received = at + timedelta(minutes=7)
    delivered = p.start_at + timedelta(seconds=1)
    clocks = iter((received, delivered))
    db = tmp_path / "shift"
    with TestClient(create_app(clock=clocks.__next__, latent_database=db)) as client:
        response = client.post(ENDPOINT, json=raw, headers={"Idempotency-Key": "point-lits"})
        assert response.status_code == 200, response.text
        r = response.json()
        assert r["shift_plan"]["live_record"]["received_at"] == received.isoformat()
        assert r["shift_plan"]["status"] == "window_closed"
        assert r["shift_plan"]["rule_plan_id"] == r["selected_plan"] == "no_op"
        assert [a["executable_at_issue"] for a in r["plans"]] == [True, False]
        for arm in r["plans"]:
            assert received + timedelta(minutes=arm["cleaning_priority"]["start_min"]) == p.start_at
    with TestClient(create_app(clock=lambda: delivered, latent_database=db)) as client:
        assert (
            client.post(ENDPOINT, json=raw, headers={"Idempotency-Key": "point-lits"}).json() == r
        )
        assert client.get(f"{ENDPOINT}/{r['forecast_id']}").json() == r
        assert client.post(ENDPOINT, json=raw).status_code == 422

    other = deepcopy(raw)
    other["shift_plan"].update(
        planned_unit_id=p.alternative_unit_id, alternative_unit_id=p.planned_unit_id
    )
    with TestClient(
        create_app(clock=lambda: received, latent_database=tmp_path / "race")
    ) as client:

        def submit(packet: dict[str, Any]) -> int:
            return int(client.post(ENDPOINT, json=packet).status_code)

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(submit, (raw, other))) == [200, 409]


@pytest.mark.parametrize("by_id", [True, False])
def test_only_the_attested_shift_exposure_enters_the_factual_followup(
    tmp_path: Path, by_id: bool
) -> None:
    req = example()
    shift = req.shift_plan
    assert shift and shift.planned_unit_id
    planned_unit = shift.planned_unit_id
    at = req.origin.at
    # The clinical team's existing priority can already have started at delivery.
    shift = shift.model_copy(update={"start_at": at})
    req = req.model_copy(update={"shift_plan": shift})
    issued_at = at + timedelta(seconds=3)
    end = at + timedelta(hours=4)
    ticks = iter((at, issued_at, end))
    with TestClient(
        create_app(clock=ticks.__next__, latent_database=tmp_path / "factual")
    ) as client:
        response = client.post(ENDPOINT, json=req.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        archive = response.json()
        assert archive["shift_plan"]["status"] == "window_closed"
        priority = shift.priority(planned_unit, at)
        rows = realized(req, Candidate(id="actual", cleaning_priority=priority), 836)
        frames = [
            {
                "at": t,
                "available_at": t,
                "wards": {
                    w.id: {
                        "waiting": int(v[0]),
                        "occupied": int(v[1]),
                        "nursing_backlog_minutes": v[2],
                    }
                    for w, v in zip(req.origin.wards, row, strict=True)
                },
            }
            for t, row in zip(archive["target_times"], rows, strict=True)
        ]
        exposure = (
            {"executed_plan_id": "no_op"}
            if by_id
            else {"executed_exposure": {"cleaning_priority": priority.model_dump(mode="json")}}
        )
        post = client.post(
            "/hybrid/latent/outcome",
            json={
                "forecast_id": archive["forecast_id"],
                "hospital_id": req.origin.hospital_id,
                "frames": frames,
                "available_at": end.isoformat(),
                **exposure,
            },
        )
        assert post.status_code == 200, post.text
        receipt = post.json()
        assert receipt["executed_arm"] == "no_op" and receipt["intervals_updated"]
        assert not receipt["graph_updated"]
        assert client.get(f"{ENDPOINT}/{archive['forecast_id']}").json() == archive


def test_transport_check_only_when_answer_is_timely_and_changes_choice() -> None:
    req = example()
    plan = req.shift_plan
    assert plan and plan.transport_check

    def evidence(supports: bool) -> dict[str, Any]:
        unit = {"requires_review": False}
        return {
            "plans": [
                {
                    "id": "shift-change",
                    "requires_unit_review": False,
                    "benefit_unconfirmed": not supports,
                    "unit_wait_effects": {"U0": unit},
                    "verification": {
                        "unit_wait_effects": {"U0": unit},
                        "gain_lower_95": 2,
                        "gain_vs_no_op": 5,
                    },
                }
            ]
        }

    yes, no = evidence(True), evidence(False)
    at = req.origin.at
    for first, second, status in (
        (yes, yes, "change_supported"),
        (no, no, "keep_unconfirmed"),
        (yes, no, "confirm_transport"),
        (no, yes, "confirm_transport"),
    ):
        assert review_shift(req, first, second, at)["status"] == status
    assert review_shift(req, yes, no, plan.transport_check.answer_by)["status"] == "keep_unresolved"
    late = plan.transport_check.model_copy(update={"answer_by": plan.start_at})
    req = req.model_copy(update={"shift_plan": plan.model_copy(update={"transport_check": late})})
    assert review_shift(req, no, yes, at)["status"] == "keep_unresolved"
    assert (
        review_shift(req, yes, yes, plan.start_at + timedelta(seconds=1))["status"]
        == "window_closed"
    )


def test_empty_or_future_information_cannot_generate_a_shift_comparison() -> None:
    raw = example().model_dump(mode="json")
    future = (datetime.fromisoformat(raw["origin"]["at"]) + timedelta(minutes=1)).isoformat()
    for changes in (
        {"recorded_at": future},
        {"planned_unit_id": "unknown"},
        {"alternative_unit_id": "U1"},
        {"transport_check": {**raw["shift_plan"]["transport_check"], "known_at": future}},
    ):
        with pytest.raises(ValidationError):
            ScenarioRequest.model_validate({**raw, "shift_plan": {**raw["shift_plan"], **changes}})
    invalid_packets: list[dict[str, Any]] = [
        {"generate_plans": True},
        {"bed_turnover": None},
        {"departure_bookings": []},
        {"horizon_hours": 8},
    ]
    for packet_change in invalid_packets:
        with pytest.raises(ValidationError):
            ScenarioRequest.model_validate({**raw, **packet_change})


def test_delayed_transport_can_reverse_the_issued_choice(tmp_path: Path) -> None:
    req = next(islice(shifts(9050), 3, None))
    at = req.origin.at

    def stamp(minutes: int) -> str:
        return (at + timedelta(minutes=minutes)).isoformat()

    raw = req.model_dump(mode="json")
    stay = next(s for s in req.stays if s.unit_id == "U0")
    # Deliberately permissive limits exercise the independent-gain and information
    # gates on this constructed case. These are not proposed site tolerances.
    for threshold in raw["thresholds"].values():
        threshold.update(max_added_wait_patient_minutes=2000.0, max_wait_exceedance_probability=1.0)
    raw.update(
        plans=[],
        generate_plans=False,
        samples=32,
        departure_bookings=[
            {
                "stay_id": stay.id,
                "available_at": stamp(0),
                "ready_at": stamp(0),
                "transport_at": stamp(5),
                "smr_at": stamp(0),
                "handoff_median_minutes": 5.0,
            }
        ],
        shift_plan={
            "recorded_at": stamp(0),
            "start_at": stamp(20),
            "end_at": stamp(135),
            "planned_unit_id": "U0",
            "alternative_unit_id": "U1",
            "transport_check": {
                "stay_id": stay.id,
                "known_at": stamp(0),
                "answer_by": stamp(3),
                "delayed_transport_at": stamp(210),
            },
        },
    )
    db = tmp_path / "conditional"
    for elapsed, expected in ((1, "confirm_transport"), (4, "keep_unresolved")):
        ticks = iter((at, at + timedelta(minutes=elapsed)))
        with TestClient(create_app(clock=ticks.__next__, latent_database=db)) as client:
            response = client.post(
                ENDPOINT, json=raw, headers={"Idempotency-Key": f"issue-{elapsed}"}
            )
            assert response.status_code == 200, response.text
            result = response.json()
            review = result["shift_plan"]
            assert review["nominal"]["supports_change"] and not review["delayed"]["supports_change"]
            assert review["status"] == expected and result["selected_plan"] == "no_op"
            assert not result["plans"][1]["available_to_recommend"]
            assert client.get(f"{ENDPOINT}/{result['forecast_id']}").json() == result
    raw["shift_plan"].pop("transport_check")
    with TestClient(create_app(clock=lambda: at, latent_database=db)) as client:
        for slot, expected in ((5, "shift-change"), (210, "no_op")):
            raw["departure_bookings"][0]["transport_at"] = stamp(slot)
            result = client.post(ENDPOINT + "/replay", json=raw).json()
            assert result["selected_plan"] == expected and result["shift_plan"]["delayed"] is None
