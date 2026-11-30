"""Build the two-ward point-lits example and its two offline replays from the API."""

import json
from datetime import timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_bed_turnover_data import redate, shifts
from services.api.hybrid_app import create_app


def example() -> ScenarioRequest:
    case = next(islice(shifts(9050), 2, None))
    body = redate(case.model_dump(), timedelta(hours=-10))
    at = body["origin"]["at"]
    stay = next(s for s in body["stays"] if s["unit_id"] == "U1")
    body.update(
        plans=[],
        generate_plans=False,
        samples=64,
        departure_bookings=[
            {
                "stay_id": stay["id"],
                "available_at": at,
                "ready_at": at,
                "transport_at": at + timedelta(minutes=105),
                "smr_at": at + timedelta(minutes=45),
                "handoff_median_minutes": 15,
            }
        ],
        shift_plan={
            "recorded_at": at - timedelta(minutes=5),
            "start_at": at + timedelta(minutes=30),
            "end_at": at + timedelta(hours=2),
            "planned_unit_id": "U1",
            "alternative_unit_id": "U0",
            "transport_check": {
                "stay_id": stay["id"],
                "known_at": at,
                "answer_by": at + timedelta(minutes=15),
                "delayed_transport_at": at + timedelta(minutes=165),
            },
        },
    )
    return ScenarioRequest.model_validate(body)


if __name__ == "__main__":
    req = example()
    packet = req.model_dump(mode="json")
    reviews = {}
    with (
        TemporaryDirectory() as tmp,
        TestClient(
            create_app(clock=lambda: req.origin.at, latent_database=Path(tmp) / "demo.sqlite")
        ) as client,
    ):
        for unit, other in (("U1", "U0"), ("U0", "U1")):
            shift = {**packet["shift_plan"], "planned_unit_id": unit, "alternative_unit_id": other}
            if unit != packet["shift_plan"]["planned_unit_id"]:
                shift["recorded_at"] = packet["origin"]["at"]
            response = client.post(
                "/hybrid/latent/scenarios/replay", json={**packet, "shift_plan": shift}
            )
            response.raise_for_status()
            reviews[unit] = response.json()["shift_plan"]
    path = Path(__file__).resolve().parents[1] / "src/fixtures/shift-plan-demo.json"
    path.write_text(
        json.dumps({"packet": packet, "reviews": reviews}, ensure_ascii=False, indent=2) + "\n"
    )
