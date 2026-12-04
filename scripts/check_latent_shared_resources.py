"""Development diagnostic for dispatch, including uncached local replay latency."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_bed_turnover_data import shifts
from services.api.hybrid_app import create_app


def cases() -> dict[str, ScenarioRequest]:
    base = next(shifts(2146))
    at = base.origin.at
    stays = [next(s for s in base.stays if s.unit_id == w.id) for w in base.origin.wards]
    result = {}
    for label, n in [("dedicated", 0), ("scarce", 1), ("spare", len(stays))]:
        assets = [
            {"id": f"{kind}{i}", "kind": kind} for kind in ("transport", "smr") for i in range(n)
        ]
        raw: dict[str, Any] = {
            **base.model_dump(),
            "samples": 64,
            "generate_plans": False,
            "plans": [],
        }
        if n:
            raw["shared_resources"] = {
                "hospital_id": base.origin.hospital_id,
                "available_at": at,
                "assets": assets,
            }

        legs: dict[str, Any] = {
            kind: {
                "earliest_at": at,
                "compatible": [a["id"] for a in assets if a["kind"] == kind],
                "hold_minutes": minutes,
            }
            if n
            else at
            for kind, minutes in (("transport", 45), ("smr", 300))
        }
        raw["departure_bookings"] = [
            {
                "stay_id": s.id,
                "ready_at": at,
                "available_at": at,
                "transport_at": legs["transport"],
                "smr_at": legs["smr"],
                "handoff_median_minutes": 10,
            }
            for s in stays
        ]
        result[label] = ScenarioRequest.model_validate(raw)
    return result


def diagnostic(repeats: int = 40) -> dict[str, Any]:
    requests = cases()
    times: dict[str, list[float]] = {k: [] for k in requests}
    exits: dict[str, list[float]] = {k: [] for k in requests}
    with (
        TemporaryDirectory() as directory,
        TestClient(
            create_app(
                clock=lambda: requests["dedicated"].origin.at,
                latent_database=Path(directory) / "archive",
            )
        ) as client,
    ):
        for i in range(repeats + 3):
            paths = {}
            for k in np.roll(list(requests), i).tolist():
                req = requests[k]
                body = {**req.model_dump(mode="json"), "seed": 407 + i}
                start = perf_counter()
                response = client.post("/hybrid/latent/scenarios/replay", json=body)
                elapsed = 1000 * (perf_counter() - start)
                response.raise_for_status()
                result = response.json()
                paths[k] = result["plans"][0]["mean"]
                if i >= 3:
                    times[k].append(elapsed)
                    booked = {b.stay_id for b in req.departure_bookings}
                    exits[k].append(
                        sum(
                            sum(s["exit_draws_by_step"])
                            for s in result["stays"]
                            if s["id"] in booked
                        )
                        / req.samples
                    )
            np.testing.assert_allclose(paths["dedicated"], paths["spare"], atol=1e-6, rtol=1e-6)
    return {
        k: {
            "requests": len(times[k]),
            "median_ms": float(np.median(times[k])),
            "p95_ms": float(np.quantile(times[k], 0.95)),
            "mean_booked_exits_h4": float(np.mean(exits[k])),
        }
        for k in requests
    }


if __name__ == "__main__":
    print(json.dumps(diagnostic(), indent=2))
