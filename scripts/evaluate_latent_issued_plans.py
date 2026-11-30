"""Score only live, archived cockpit decisions on two paired synthetic H4 cohorts."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any

import numpy as np
import torch
from fastapi.testclient import TestClient

from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts.latent_bed_turnover_data import TEST_SITES, realized, shifts
from services.api.hybrid_app import create_app

ENDPOINT = "/hybrid/latent/scenarios"
POLICIES = ("cleaning_census", "immediate_release")
COHORTS = {"review": TEST_SITES, "new_sites": range(2700, 2732)}


def issued(
    req: ScenarioRequest, database: Path, cleaning: bool, *, use_request_plans: bool = False
) -> dict[str, Any]:
    at = req.origin.at
    delivery = at + timedelta(seconds=1)
    clock = iter((at, delivery))
    body = req.model_dump(mode="json")
    if not use_request_plans:
        body.update(generate_plans=True, plans=[])
    if not cleaning:
        body.pop("bed_turnover")
    with TestClient(create_app(latent_database=database, clock=clock.__next__)) as client:
        post = client.post(ENDPOINT, json=body)
        post.raise_for_status()
        result = post.json()
        snapshot = client.get(f"{ENDPOINT}/{result['forecast_id']}")
        snapshot.raise_for_status()
        archive: dict[str, Any] = snapshot.json()
    if (
        archive != result
        or archive["mode"] != "live"
        or datetime.fromisoformat(archive["decision_at"]) != at
        or datetime.fromisoformat(archive["issued_at"]) != delivery
    ):
        raise ValueError("Expected the original live archive with the specified delivery clock")
    return archive


def outcome(req: ScenarioRequest, choice: Candidate | None, seed: int) -> Array:
    paths = np.stack([realized(req, choice, seed + j) for j in range(4)], axis=1)
    return np.asarray(wait_by_unit(req, paths).mean(axis=0))


def evaluate_arm(
    req: ScenarioRequest, archive: dict[str, Any], hold: Array, seed: int
) -> dict[str, Any]:
    plan = next(p for p in archive["plans"] if p["id"] == archive["selected_plan"])
    if set(plan["unit_wait_effects"]) != set(req.thresholds):
        raise ValueError("Incomplete unit-level comparison")
    decision = datetime.fromisoformat(archive["action_reference_at"])
    delivery = datetime.fromisoformat(archive["issued_at"])
    controls = [*plan["moves"]]
    if plan["cleaning_priority"]:
        controls.append(plan["cleaning_priority"])
    late = delivery >= datetime.fromisoformat(archive["target_times"][-1]) or any(
        decision + timedelta(minutes=m["start_min"]) < delivery for m in controls
    )
    late = late or any(
        datetime.fromisoformat(o["accept_at"]) < delivery for o in plan.get("departure_offers", [])
    )
    breaches = [
        uid
        for uid, effect in plan["unit_wait_effects"].items()
        if effect["expected_added_patient_minutes"]
        > req.thresholds[uid].max_added_wait_patient_minutes
        or effect["probability_above_limit"] > req.thresholds[uid].max_wait_exceedance_probability
    ]
    if late or breaches or not plan["available_to_recommend"]:
        raise ValueError(f"Invalid automatic decision in {archive['forecast_id']}")
    active = plan["id"] != "no_op"
    if active:
        chosen = Candidate(
            id=plan["id"],
            moves=plan["moves"],
            cleaning_priority=plan["cleaning_priority"],
            departure_offer_ids=tuple(o["id"] for o in plan.get("departure_offers", [])),
        )
        added = outcome(req, chosen, seed) - hold
    else:
        added = np.zeros_like(hold)
    return {
        "id": plan["id"],
        "forecast_id": archive["forecast_id"],
        "weights": (archive["graph_sha256"], archive["heads_sha256"]),
        "review_id": archive["review_plan_id"],
        "automatic_action": int(active),
        "arbitrations": int(archive["recommendation_status"] == "review_required"),
        "late_selections": int(late),
        "unit_limit_violations": len(breaches),
        "realized_increase_in_any_unit": int(np.any(added > 0)),
        "gain_vs_hold": -float(added.sum()),
    }


def evaluate_site(site: int, *, directory: Path) -> dict[str, Any]:
    torch.set_num_threads(1)
    database = directory / f"site-{site}.sqlite"
    arms: dict[str, list[dict[str, Any]]] = {policy: [] for policy in POLICIES}
    example = None
    for i, req in enumerate(shifts(site)):
        seed = 60_000_000 + site * 128 + i * 8
        hold = outcome(req, None, seed)
        for policy in POLICIES:
            archive = issued(req, database, policy == "cleaning_census")
            result = evaluate_arm(req, archive, hold, seed)
            arms[policy].append(result)
            if (site, i, policy) == (2319, 2, "cleaning_census"):
                review = next((p for p in archive["plans"] if p["id"] == result["review_id"]), None)
                example = {
                    "site": site,
                    "shift_index": i,
                    "forecast_id": result["forecast_id"],
                    "selected_plan": result["id"],
                    "review_plan": result["review_id"],
                    "review_unit_effects": review["unit_wait_effects"] if review else None,
                }
    counts = (
        "automatic_action",
        "arbitrations",
        "late_selections",
        "unit_limit_violations",
        "realized_increase_in_any_unit",
    )
    summary = {
        policy: {
            **{key: sum(r[key] for r in rows) for key in counts},
            "gain_vs_hold": float(np.mean([r["gain_vs_hold"] for r in rows])),
        }
        for policy, rows in arms.items()
    }
    weights = {r["weights"] for rows in arms.values() for r in rows}
    if len(weights) != 1:
        raise ValueError("Forecast weights changed within a paired site")
    return {
        "site": site,
        "shifts": len(arms["cleaning_census"]),
        "arms": summary,
        "example": example,
        "weights": weights.pop(),
    }


def summarize(sites: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(sites)
    index = np.random.default_rng(9155).integers(0, n, (3000, n))

    def estimate(values: Array) -> dict[str, Any]:
        return {
            "mean": float(values.mean()),
            "ci95": np.quantile(values[index].mean(axis=1), [0.025, 0.975]).tolist(),
        }

    gains = {p: np.array([s["arms"][p]["gain_vs_hold"] for s in sites]) for p in POLICIES}
    contrast = estimate(gains["cleaning_census"] - gains["immediate_release"])
    if len({s["weights"] for s in sites}) != 1:
        raise ValueError("Forecast weights changed between sites")
    graph_hash, heads_hash = sites[0]["weights"]
    return {
        "sites": n,
        "shifts": sum(s["shifts"] for s in sites),
        "gain_over_immediate_release_patient_minutes": contrast,
        "gain_lower_bound_positive": contrast["ci95"][0] > 0,
        "graph_sha256": graph_hash,
        "heads_sha256": heads_hash,
        "policies": {
            p: {
                **{
                    k: sum(s["arms"][p][k] for s in sites)
                    for k in sites[0]["arms"][p]
                    if k != "gain_vs_hold"
                },
                "gain_vs_hold_patient_minutes": estimate(gains[p]),
            }
            for p in POLICIES
        },
        "site_results": [
            {k: v for k, v in site.items() if k not in {"example", "weights"}} for site in sites
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive-dir", type=Path)
    args = parser.parse_args()
    results: dict[str, Any] = {
        "scope": "Live HTTP decisions on synthetic shifts; no human arbitrations assumed executed",
        "protocol_commit": "0e8e782",
        "delivery_delay_seconds": 1,
        "forecast_draws": 32,
        "evaluation_draws": 4,
        "site_bootstrap_draws": 3000,
        "cohorts": {},
    }
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        if args.archive_dir:
            args.archive_dir.mkdir(parents=True, exist_ok=True)
            directory = Path(mkdtemp(prefix="issued-", dir=args.archive_dir))
            print(f"Live archives: {directory}", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for name, sites in COHORTS.items():
                rows = list(pool.map(partial(evaluate_site, directory=directory), sites))
                results["cohorts"][name] = summarize(rows)
                if name == "review":
                    results["review_case"] = next(r["example"] for r in rows if r["example"])
                print(
                    name,
                    results["cohorts"][name]["gain_over_immediate_release_patient_minutes"],
                    flush=True,
                )
    args.output.write_text(json.dumps(results, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
