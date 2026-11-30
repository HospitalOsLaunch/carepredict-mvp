import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world import scenario_archive, scenarios
from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.shift_plan import review_shift
from scripts.latent_bed_turnover_benchmark import graph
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


@pytest.mark.parametrize(
    ("readout", "same_opening", "graph_calls"),
    [("work_only", False, 1), ("action_state", True, 1), ("no_latent", False, 0)],
)
def test_transport_sensitivity_matches_a_full_independent_replay(
    readout: str,
    same_opening: bool,
    graph_calls: int,
) -> None:
    req = example()
    at = req.origin.at
    packet = req.model_dump(mode="json")
    packet["flow_readout"] = readout
    if same_opening:
        packet["departure_bookings"][0]["smr_at"] = (at + timedelta(minutes=200)).isoformat()
    lagged, _ = scenario_archive.receive_request(packet, at + timedelta(minutes=7.5))
    with (
        patch.object(scenarios, "latent_path", wraps=scenarios.latent_path) as paths,
        patch.object(scenarios, "common_tape", wraps=scenarios.common_tape) as tapes,
        patch.object(scenarios, "simulate", wraps=scenarios.simulate) as simulations,
    ):
        combined = scenarios.explore(lagged, graph(), 0)["shift_plan"]
        assert paths.call_count == graph_calls and tapes.call_count == 2
        assert simulations.call_count == (4 if same_opening else 8)
    # Recompute the complete delayed report through the nominal-only entry point.
    check = packet["shift_plan"].pop("transport_check")
    packet["departure_bookings"][0]["transport_at"] = check["delayed_transport_at"]
    delayed, _ = scenario_archive.receive_request(packet, lagged.origin.at)
    assert combined["delayed"] == scenarios.explore(delayed, graph(), 0)["shift_plan"]["nominal"]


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
        assert response.headers["X-HospitalOS-Received-At"] == received.isoformat()
        assert r["shift_plan"]["live_record"]["received_at"] == received.isoformat()
        assert r["shift_plan"]["status"] == "window_closed"
        assert r["shift_plan"]["rule_plan_id"] == r["selected_plan"] == "no_op"
        assert [a["executable_at_issue"] for a in r["plans"]] == [True, False]
        for arm in r["plans"]:
            assert received + timedelta(minutes=arm["cleaning_priority"]["start_min"]) == p.start_at
    with TestClient(create_app(clock=lambda: delivered, latent_database=db)) as client:
        retry = client.post(ENDPOINT, json=raw, headers={"Idempotency-Key": "point-lits"})
        assert retry.json() == r
        assert retry.headers["X-HospitalOS-Received-At"] == delivered.isoformat()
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


def test_conflicting_retry_cannot_seal_another_shift_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = example()
    assert req.shift_plan
    first = req.model_dump(mode="json")
    other = deepcopy(first)
    other["shift_plan"]["end_at"] = (req.shift_plan.end_at + timedelta(minutes=15)).isoformat()
    entered, release = Event(), Event()

    def pause_first(packet: ScenarioRequest, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if packet.shift_plan == req.shift_plan:
            entered.set()
            assert release.wait(10)
        return scenarios.explore(packet, *args, **kwargs)

    monkeypatch.setattr(scenario_archive, "explore", pause_first)
    with (
        TestClient(
            create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "claim")
        ) as c,
        ThreadPoolExecutor(1) as pool,
    ):
        headers = {"Idempotency-Key": "same-delivery"}
        pending = pool.submit(c.post, ENDPOINT, json=first, headers=headers)
        try:
            assert entered.wait(10)
            collision = c.post(ENDPOINT, json=other, headers=headers)
        finally:
            release.set()
        response = pending.result()
        other["shift_plan"].update(planned_unit_id="U0", alternative_unit_id="U1")
        corrected = c.post(ENDPOINT, json=other, headers={"Idempotency-Key": "second-delivery"})
        assert (response.status_code, collision.status_code, corrected.status_code) == (
            200,
            409,
            200,
        )
        assert c.post(ENDPOINT, json=first, headers=headers).json() == response.json()


def test_interrupted_live_calculation_can_resume_its_original_key_and_plan(tmp_path: Path) -> None:
    req = example()
    raw = req.model_dump(mode="json")
    at = req.origin.at
    db = tmp_path / "interrupted"
    key = {"Idempotency-Key": "point"}
    with (
        TestClient(
            create_app(clock=lambda: at, latent_database=db), raise_server_exceptions=False
        ) as c,
        patch.object(scenario_archive, "explore", side_effect=RuntimeError("interrupted")),
    ):
        assert c.post(ENDPOINT, json=raw, headers=key).status_code == 500
    with TestClient(create_app(clock=lambda: at + timedelta(seconds=1), latent_database=db)) as c:
        assert (
            c.post(ENDPOINT, json={**raw, "seed": raw["seed"] + 1}, headers=key).status_code == 409
        )
        retry = c.post(ENDPOINT, json=raw, headers=key)
        assert retry.status_code == 200
        assert retry.json()["shift_plan"]["live_record"]["received_at"] == at.isoformat()
        assert c.post(ENDPOINT, json=raw, headers=key).json() == retry.json()
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM scenario_pending_keys").fetchone() == (0,)


@pytest.mark.parametrize("by_id", [True, False])
@pytest.mark.parametrize("inherited", [True, False])
def test_only_the_attested_shift_exposure_enters_the_factual_followup(
    tmp_path: Path, by_id: bool, inherited: bool
) -> None:
    req = example()
    shift = req.shift_plan
    assert shift and shift.planned_unit_id
    planned_unit = shift.planned_unit_id
    at = req.origin.at
    # The clinical team's existing priority can already have started at delivery.
    shift = shift.model_copy(update={"start_at": at})
    req = req.model_copy(update={"shift_plan": shift})
    if inherited:
        packet = req.model_dump(mode="json")
        packet["shift_plan"]["planned_unit_id"] = None
        packet["bed_turnover"]["confirmed_priority"] = {
            "unit_id": planned_unit,
            "start_at": at.isoformat(),
            "end_at": shift.end_at.isoformat(),
            "available_at": at.isoformat(),
        }
        req = ScenarioRequest.model_validate(packet)
    issued_at = at + timedelta(seconds=3)
    end = at + timedelta(hours=4)
    ticks = iter((at, issued_at, end))
    with TestClient(
        create_app(clock=ticks.__next__, latent_database=tmp_path / "factual")
    ) as client:
        response = client.post(ENDPOINT, json=req.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        archive = response.json()
        if inherited:
            with closing(sqlite3.connect(tmp_path / "factual")) as db, db:
                fid = archive["forecast_id"]
                saved = json.loads(
                    db.execute(
                        "SELECT effective_request FROM scenario_issues WHERE id=?", (fid,)
                    ).fetchone()[0]
                )
                assert saved["shift_plan"]["planned_unit_id"] is None
                if by_id:
                    # A pre-fix archive omitted the null from its stored request.
                    del saved["shift_plan"]["planned_unit_id"]
                    db.execute(
                        "UPDATE scenario_issues SET effective_request=? WHERE id=?",
                        (json.dumps(saved), fid),
                    )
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
            else {
                "executed_exposure": {}
                if inherited
                else {"cleaning_priority": priority.model_dump(mode="json")}
            }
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


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
@pytest.mark.parametrize("by_id", [True, False])
def test_shift_change_receipt_obeys_the_same_delivery_boundary_as_its_id(
    tmp_path: Path, offset_us: int, by_id: bool
) -> None:
    req = example()
    at = req.origin.at
    start = at + timedelta(minutes=5)
    assert req.shift_plan
    req = req.model_copy(
        update={"shift_plan": req.shift_plan.model_copy(update={"start_at": start})}
    )
    ticks = iter((at, start + timedelta(microseconds=offset_us), at + timedelta(hours=4)))
    with TestClient(create_app(clock=ticks.__next__, latent_database=tmp_path / "boundary")) as c:
        issue = c.post(ENDPOINT, json=req.model_dump(mode="json")).json()
        arm = next(p for p in issue["plans"] if p["id"] == "shift-change")
        assert arm["executable_at_issue"] is (offset_us < 0)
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
            for t, row in zip(issue["target_times"], arm["examples"][0], strict=True)
        ]
        exposure = (
            {"executed_plan_id": arm["id"]}
            if by_id
            else {"executed_exposure": {"cleaning_priority": arm["cleaning_priority"]}}
        )
        outcome = c.post(
            "/hybrid/latent/outcome",
            json={
                "forecast_id": issue["forecast_id"],
                "hospital_id": req.origin.hospital_id,
                "available_at": frames[-1]["at"],
                "frames": frames,
                **exposure,
            },
        )
        if offset_us < 0:
            assert outcome.status_code == 200 and outcome.json()["executed_arm"] == arm["id"]
        else:
            assert outcome.status_code == 422
            assert c.get(f"{ENDPOINT}/{issue['forecast_id']}/outcome").json() is None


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
    direct = scenarios.explore(ScenarioRequest.model_validate(raw), graph(), 0)
    assert direct["shift_plan"]["status"] == "confirm_transport"
    assert direct["selected_plan"] == "no_op"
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
            assert result["recommendation_status"] == (
                "review_required" if expected == "confirm_transport" else "ready"
            )
            assert not result["plans"][1]["available_to_recommend"]
            assert client.get(f"{ENDPOINT}/{result['forecast_id']}").json() == result
    raw["shift_plan"].pop("transport_check")
    with TestClient(create_app(clock=lambda: at, latent_database=db)) as client:
        for slot, expected in ((5, "shift-change"), (210, "no_op")):
            raw["departure_bookings"][0]["transport_at"] = stamp(slot)
            result = client.post(ENDPOINT + "/replay", json=raw).json()
            assert result["selected_plan"] == expected and result["shift_plan"]["delayed"] is None
