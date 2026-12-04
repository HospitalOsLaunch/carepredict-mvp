"""Physical allocation invariants and end-to-end shared dispatch replay."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world.resource_queue import allocate
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import common_tape, explore, heads, simulate
from scripts.latent_bed_turnover_benchmark import check_conservation, graph
from scripts.latent_bed_turnover_data import eight_hours, shifts
from services.api.hybrid_app import create_app


def packet() -> dict[str, Any]:
    base = next(shifts(2146))
    at = base.origin.at
    stays = [next(s for s in base.stays if s.unit_id == w.id) for w in base.origin.wards]
    return {
        **base.model_dump(),
        "samples": 32,
        "generate_plans": False,
        "plans": [],
        "shared_resources": {
            "hospital_id": base.origin.hospital_id,
            "available_at": at,
            "compare_priorities": [s.unit_id for s in stays],
            "assets": [
                {
                    "id": "T",
                    "kind": "transport",
                    "blocks": [
                        {
                            "start_at": at,
                            "end_at": at + timedelta(minutes=60),
                            "reason": "confirmed",
                        }
                    ],
                },
                {"id": "B", "kind": "smr"},
            ],
        },
        "departure_bookings": [
            {
                "stay_id": s.id,
                "ready_at": at,
                "available_at": at,
                "handoff_median_minutes": 5,
                "transport_at": {"earliest_at": at, "compatible": ["T"], "hold_minutes": 30},
                "smr_at": {"earliest_at": at, "compatible": ["B"], "hold_minutes": 300},
            }
            for s in stays
        ],
    }


def test_joint_dispatch_priority_and_exact_half_open_release() -> None:
    req = ScenarioRequest.model_validate(packet())
    a, b = [x.stay_id for x in req.departure_bookings]
    ready = {a: np.full(req.samples, 10.0), b: np.full(req.samples, 20.0)}
    keep = allocate(req, ready, None)
    change = allocate(req, ready, req.origin.wards[1].id)
    assert np.all(keep.exits[a] == 60) and np.all(keep.exits[b] == 360)
    assert np.all(change.exits[b] == 60) and np.all(change.exits[a] == 360)
    assert change.report(req, keep, None)["effects"][0]["added_minutes"] == 300
    # No intentional idling for a future high-priority request.
    ready[b][:] = 61
    assert np.all(allocate(req, ready, req.origin.wards[1].id).exits[a] == 60)


def test_future_blocks_compatibility_and_no_partial_holds() -> None:
    raw = packet()
    at = raw["origin"]["at"]
    assets = raw["shared_resources"]["assets"]
    assets[0]["blocks"] = [
        {
            "start_at": at + timedelta(minutes=20),
            "end_at": at + timedelta(minutes=50),
            "reason": "unavailable",
        }
    ]
    assets[1]["blocks"] = [
        {
            "start_at": at + timedelta(minutes=310),
            "end_at": at + timedelta(minutes=400),
            "reason": "confirmed",
        }
    ]
    assets.append({"id": "other", "kind": "smr"})
    first, second = raw["departure_bookings"]
    second["smr_at"]["compatible"] = ["other"]
    req = ScenarioRequest.model_validate(raw)
    a, b = first["stay_id"], second["stay_id"]
    result = allocate(req, {a: np.zeros(req.samples), b: np.ones(req.samples)}, None)
    assert np.all(result.exits[a] == 400)
    assert np.all(result.exits[b] == 50)
    # A dated cancellation is represented by the next inventory without the block.
    assets[1]["blocks"] = []
    changed = allocate(
        ScenarioRequest.model_validate(raw),
        {a: np.zeros(req.samples), b: np.ones(req.samples)},
        None,
    )
    assert np.all(changed.exits[a] == 50) and np.all(changed.exits[b] == 80)


def test_spare_capacity_removes_competition_and_order_dependence() -> None:
    raw = packet()
    assets = raw["shared_resources"]["assets"]
    assets[0]["blocks"] = []
    assets.extend([{"id": "T2", "kind": "transport"}, {"id": "B2", "kind": "smr"}])
    for b in raw["departure_bookings"]:
        b["transport_at"]["compatible"].append("T2")
        b["smr_at"]["compatible"].append("B2")
    req = ScenarioRequest.model_validate(raw)
    ready = {b.stay_id: np.arange(req.samples, dtype=float) for b in req.departure_bookings}
    before = allocate(req, ready, None)
    raw["departure_bookings"].reverse()
    assets.reverse()
    after = allocate(ScenarioRequest.model_validate(raw), ready, None)
    assert before.examples == after.examples
    for key in ready:
        np.testing.assert_array_equal(before.exits[key], ready[key])


@pytest.mark.parametrize(
    "bad",
    [
        "site",
        "future",
        "duplicate",
        "overlap",
        "unknown",
        "wrong_kind",
        "duration",
        "past",
        "priority",
        "missing",
    ],
)
def test_invalid_inventory_rejected(bad: str) -> None:
    raw = packet()
    inv = raw["shared_resources"]
    asset = inv["assets"][0]
    need = raw["departure_bookings"][0]["transport_at"]
    if bad == "site":
        inv["hospital_id"] = "other"
    elif bad == "future":
        inv["available_at"] += timedelta(seconds=1)
    elif bad == "duplicate":
        inv["assets"].append(asset)
    elif bad == "overlap":
        asset["blocks"] *= 2
    elif bad == "unknown":
        need["compatible"] = ["absent"]
    elif bad == "wrong_kind":
        need["compatible"] = ["B"]
    elif bad == "duration":
        need["hold_minutes"] = 0
    elif bad == "past":
        need["earliest_at"] -= timedelta(seconds=1)
    elif bad == "priority":
        inv["compare_priorities"] = ["unknown"]
    else:
        del raw["shared_resources"]
    with pytest.raises(ValidationError):
        ScenarioRequest.model_validate(raw)


def test_shared_paths_conserve_stocks_and_h4_prefix() -> None:
    req = ScenarioRequest.model_validate(packet())
    longer = eight_hours(req)
    weights, model = heads(), graph()
    paths = []
    for r in (req, longer):
        tape = common_tape(r, weights)
        allocation = tape.census.dispatch(r, (), r.origin.wards[1].id)
        assert allocation
        path = simulate(r, model, (), weights, tape, allocation=allocation)
        check_conservation(r, path)
        paths.append(path)
        for booking in r.departure_bookings:
            steps = tape.census.booked_steps(r, booking, (), allocation)
            np.testing.assert_array_equal(
                steps,
                np.searchsorted(tape.census.grid, allocation.exits[booking.stay_id], side="right"),
            )
    np.testing.assert_allclose(paths[0], paths[1][: req.steps], rtol=1e-6, atol=1e-6)


def test_archive_replays_indirect_effects_and_blocks_live(tmp_path: Path) -> None:
    req = ScenarioRequest.model_validate(packet())
    url = "/hybrid/latent/scenarios"
    body = req.model_dump(mode="json")
    with TestClient(
        create_app(clock=lambda: req.origin.at, latent_database=tmp_path / "db")
    ) as client:
        assert client.post(url, json=body).status_code == 422
        response = client.post(url + "/replay", json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["recommendation_status"] == "comparison_only"
        assert result["reference_key"] is None
        assert all(not p["available_to_recommend"] for p in result["plans"])
        assert client.get(url + "/" + result["forecast_id"]).json() == result
        for plan in result["plans"][1:]:
            priority = plan["dispatch"]["priority_unit"]
            assert len(plan["stay_overrides"]) == 2
            for row in plan["stay_overrides"]:
                assert row["departure_basis"] == "shared_dispatch_draws"
                assert row["exit_within_horizon"] == sum(row["exit_draws_by_step"]) / req.samples
                assert row["exit_within_horizon"] == float(row["unit_id"] == priority)
            assert sum(e["added_minutes"] for e in plan["dispatch"]["effects"]) == pytest.approx(0)


def test_flexible_job_leaves_unique_compatible_assets_to_the_other_unit() -> None:
    raw = packet()
    raw["shared_resources"]["assets"].extend(
        [{"id": "T2", "kind": "transport"}, {"id": "B2", "kind": "smr"}]
    )
    first, second = raw["departure_bookings"]
    first["transport_at"]["compatible"].append("T2")
    first["smr_at"]["compatible"].append("B2")
    req = ScenarioRequest.model_validate(raw)
    ready = {b.stay_id: np.full(req.samples, 60.0) for b in req.departure_bookings}
    result = allocate(req, ready, req.origin.wards[0].id)
    assert all(np.all(t == 60) for t in result.exits.values())
    assert {r["asset_id"] for r in result.examples[0] if r["stay_id"] == second["stay_id"]} == {
        "T",
        "B",
    }


def test_learned_downstream_delay_and_dedicated_offer_propagate_to_competitor() -> None:
    raw = packet()
    at = raw["origin"]["at"]
    first, second = raw["departure_bookings"]
    first["smr_at"] = {"requested_at": at, "earliest_at": at + timedelta(minutes=180)}
    first["offers"] = [
        {"id": "early", "resource": "smr", "available_at": at, "accept_at": at, "slot_at": at}
    ]
    second["smr_at"] = at + timedelta(minutes=50)
    raw["shared_resources"]["assets"] = raw["shared_resources"]["assets"][:1]
    raw["delay_learning"] = {
        "history": [
            {
                "hospital_id": raw["origin"]["hospital_id"],
                "resource": "smr",
                "operation_id": str(i),
                "started_at": at - timedelta(minutes=20 * i),
                "observed_until": at,
                "available_at": at,
                "status": "completed",
            }
            for i in range(1, 9)
        ]
    }
    raw["plans"] = [{"id": "secure", "departure_offer_ids": ["early"]}]

    req = ScenarioRequest.model_validate(raw)
    result = explore(req, graph(), 0)
    plan = next(p for p in result["plans"] if p["id"] == "secure")
    assert {s["id"] for s in plan["stay_overrides"]} == {first["stay_id"], second["stay_id"]}
    effects = plan["dispatch"]["effects"]
    assert effects[0]["added_minutes"] < 0 < effects[1]["added_minutes"]
    assert "shared_dispatch_draws" in {s["departure_basis"] for s in plan["stay_overrides"]}


def test_random_calendars_never_double_assign_or_split_joint_dispatch() -> None:
    rng = np.random.default_rng(407)
    base = next(shifts(2146))
    at = base.origin.at
    for _ in range(40):
        raw = packet()
        raw["samples"] = 8
        inv = raw["shared_resources"]
        inv["compare_priorities"] = []
        windows: dict[str, list[tuple[float, float]]] = {}
        inv["assets"] = []
        for kind in ("transport", "smr"):
            for i in range(3):
                asset = f"{kind}{i}"
                start = int(rng.integers(0, 100))
                windows[asset] = [(start, start + 45)]
                inv["assets"].append(
                    {
                        "id": asset,
                        "kind": kind,
                        "blocks": [
                            {
                                "start_at": at + timedelta(minutes=start),
                                "end_at": at + timedelta(minutes=start + 45),
                                "reason": "confirmed",
                            }
                        ],
                    }
                )
        requests = []
        ready = {}
        for stay in base.stays[:12]:
            row = {**raw["departure_bookings"][0], "stay_id": stay.id}
            for kind in ("transport", "smr"):
                row[kind + "_at"] = {
                    "earliest_at": at,
                    "hold_minutes": int(rng.integers(5, 150)),
                    "compatible": [
                        kind + str(i) for i in rng.choice(3, int(rng.integers(1, 4)), replace=False)
                    ],
                }
            requests.append(row)
            ready[stay.id] = rng.integers(0, 120, 8).astype(float)
        raw["departure_bookings"] = requests
        req = ScenarioRequest.model_validate(raw)
        result = allocate(req, ready, base.origin.wards[0].id)
        for sample, trace in enumerate(result.examples):
            occupied = {k: v.copy() for k, v in windows.items()}
            assert len(trace) == 2 * len(requests)
            for entry in trace:
                key = entry["stay_id"]
                start, end = entry["start_min"], entry["end_min"]
                assert start == result.exits[key][sample] >= ready[key][sample]
                existing = occupied[entry["asset_id"]]
                assert all(end <= a or start >= b for a, b in existing)
                existing.append((start, end))
