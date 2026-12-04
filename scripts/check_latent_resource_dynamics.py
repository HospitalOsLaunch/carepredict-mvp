"""Development-only comparison against an independent single-team FIFO generator."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from hospitalos.latent_world.resource_dynamics import learn_resources
from hospitalos.latent_world.resource_queue import allocate
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.check_latent_shared_resources import cases
from services.api.hybrid_app import create_app


def packet(seed: int = 408) -> dict[str, Any]:
    base = cases()["scarce"]
    at = base.origin.at
    site = base.origin.hospital_id
    raw = base.model_dump()
    inventory = raw["shared_resources"]
    inventory["assets"] = inventory["assets"][:1]
    inventory["compare_priorities"] = [w.id for w in base.origin.wards]
    for booking in raw["departure_bookings"]:
        booking["transport_at"]["hold_minutes"] = "learned"
        booking["smr_at"] = at
    rng = np.random.default_rng(seed)
    history = []
    for i, total in enumerate(90 * rng.weibull(1.7, 240)):
        censor = rng.uniform(40, 200)
        end = at - timedelta(days=i + 2)
        history.append(
            {
                "hospital_id": site,
                "operation_id": str(i),
                "resource": "transport",
                "started_at": end - timedelta(minutes=float(min(total, censor))),
                "observed_until": end,
                "available_at": end,
                "status": "completed" if total <= censor else "right_censored",
            }
        )
    days = [
        {
            "hospital_id": site,
            "day_utc": at.date() - timedelta(days=i + 2),
            "available_at": at,
            "counts": rng.poisson([rate(h, at.hour) for h in range(24)]).tolist(),
        }
        for i in range(28)
    ]
    raw.update(
        seed=seed,
        samples=32,
        resource_learning={
            "observed_at": at,
            "service_history": history,
            "active": [{"asset_id": "transport0", "started_at": at - timedelta(minutes=45)}],
            "streams": [{"id": "outside", "transport": ["transport0"], "history": days}],
        },
    )
    return raw


def rate(hour: int, peak: int) -> float:
    return 0.9 if (hour - peak) % 24 < 4 else 0.08


def oracle(rng: np.random.Generator, age: float, traffic: bool) -> tuple[int, int, int]:
    # Independent FIFO recurrence. Only arrivals through H4 can affect H4.
    free = 90 * ((age / 90) ** 1.7 + rng.exponential()) ** (1 / 1.7) - age
    queue = [(70.0, 0), (130.0, 1)]
    if traffic:
        queue.extend((float(t), -1) for t in rng.uniform(0, 240, rng.poisson(3.6)))
    left = [0, 0]
    for ready, key in sorted(queue):
        start = max(free, ready)
        if start >= 240:
            break
        if key >= 0:
            left[key] = 1
        free = start + 90 * float(rng.weibull(1.7))
    return left[0], left[1], int(free >= 240)


def predictions(raw: dict[str, Any], age: int) -> dict[str, list[float]]:
    at = raw["origin"]["at"]
    data = {
        **raw["resource_learning"],
        "active": [{"asset_id": "transport0", "started_at": at - timedelta(minutes=age)}],
    }
    pause = {"start_at": at, "end_at": at + timedelta(hours=24), "available_at": at}
    median = float(
        np.median(
            [
                (r["observed_until"] - r["started_at"]).total_seconds() / 60
                for r in data["service_history"]
                if r["status"] == "completed"
            ]
        )
    )
    # Fixed comparator uses the observed completion median and ignores new demand.
    first = max(70.0, median - age)
    second = max(130.0, first + median)
    scores = {
        "fixed": [float(first < 240), float(second < 240), float(second < 240 <= second + median)]
    }
    for label, streams in [
        ("learned_service", []),
        ("learned_service_and_demand", data["streams"]),
        ("announced_stop", [{**s, "suspensions": [pause]} for s in data["streams"]]),
    ]:
        req = ScenarioRequest.model_validate(
            {**raw, "samples": 256, "resource_learning": {**data, "streams": streams}}
        )
        ready = {
            b.stay_id: np.full(req.samples, t)
            for b, t in zip(req.departure_bookings, [70.0, 130.0], strict=True)
        }
        model = learn_resources(req)
        result = allocate(req, ready, None, model)
        step = result.report(req, result, None)["resource_steps"][-1]
        scores[label] = [float((result.exits[k] < 240).mean()) for k in ready] + [
            step["resources"]["transport"]["probability_none_usable"]
        ]
    return scores


def diagnostic() -> dict[str, Any]:
    raw = packet()
    rng = np.random.default_rng(9408)
    forecasts = {a: predictions(raw, a) for a in (15, 60, 120)}
    report = {}
    for name, traffic in [("same_process", True), ("demand_stops", False)]:
        truth = np.array([[oracle(rng, a, traffic) for _ in range(3000)] for a in forecasts])
        metrics = {}
        for arm in forecasts[15]:
            if traffic and arm == "announced_stop":
                continue
            predicted = np.asarray([p[arm] for p in forecasts.values()])
            loss = ((predicted[:, None, :] - truth) ** 2).mean(axis=(0, 1))
            metrics[arm] = {
                "departure_brier": round(float(loss[:2].mean()), 4),
                "busy_brier": round(float(loss[2]), 4),
                "expected_exits": round(float(predicted[:, :2].sum(axis=1).mean()), 3),
            }
        report[name] = {
            "observed_mean_exits": round(float(truth[:, :, :2].sum(axis=2).mean()), 3),
            "metrics": metrics,
        }
    return report


def latency() -> dict[str, Any]:
    """Include fitting, serialization and archival. Alternate arms with fresh paired seeds."""
    raw = packet()
    raw["samples"] = 64
    at = raw["origin"]["at"]
    learned = ScenarioRequest.model_validate(raw)
    # Illustrative fixed calendar for the same team, stays and three priority plans.
    del raw["resource_learning"]
    raw["shared_resources"]["assets"][0]["blocks"] = [
        {"start_at": at, "end_at": at + timedelta(minutes=30), "reason": "unavailable"}
    ]
    for booking in raw["departure_bookings"]:
        booking["transport_at"]["hold_minutes"] = 75
    fixed = ScenarioRequest.model_validate(raw)
    inputs = {k: r.model_dump(mode="json") for k, r in [("fixed", fixed), ("learned", learned)]}
    times: dict[str, list[float]] = {k: [] for k in inputs}
    with (
        TemporaryDirectory() as directory,
        TestClient(
            create_app(clock=lambda: at, latent_database=Path(directory) / "archive")
        ) as client,
    ):
        for i in range(43):
            for k in list(inputs) if i % 2 else list(reversed(inputs)):
                body = {**inputs[k], "seed": 1000 + i}
                start = perf_counter()
                response = client.post("/hybrid/latent/scenarios/replay", json=body)
                elapsed = 1000 * (perf_counter() - start)
                response.raise_for_status()
                assert len(response.json()["plans"]) == 3
                if i >= 3:
                    times[k].append(elapsed)
    return {
        k: {
            "median_ms": round(float(np.median(t)), 2),
            "p95_ms": round(float(np.percentile(t, 95)), 2),
        }
        for k, t in times.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latency", action="store_true", help="Measure local API latency instead")
    print(json.dumps(latency() if parser.parse_args().latency else diagnostic(), indent=2))
