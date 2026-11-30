"""Paired prospective H4 evaluation through the live API, using synthetic development sites."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
import torch
from fastapi.testclient import TestClient

from hospitalos.latent_world.scenario_contract import Candidate, CleaningPriority, ScenarioRequest
from scripts.evaluate_latent_factual_decisions import observed_frames
from scripts.evaluate_latent_issued_plans import issued
from scripts.evaluate_latent_world import stats
from scripts.latent_bed_turnover_data import realized, shifts
from scripts.replay_latent_shifts import TARGETS, jsonlines, score
from services.api.hybrid_app import create_app

POLICIES = ("frozen", "adaptive")
DEVELOPMENT_SITES = range(6100, 6116)


def write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("x", encoding="utf-8") as out:
        for row in rows:
            out.write(
                json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
            )


def study_request(base: ScenarioRequest, index: int) -> tuple[ScenarioRequest, Candidate | None]:
    clean = Candidate(
        id="clean-U0", cleaning_priority=CleaningPriority(unit_id="U0", start_min=30, end_min=150)
    )
    req = base.model_copy(update={"plans": (clean,), "generate_plans": False, "samples": 64})
    return req, clean if index in (2, 5) else None


def factual_truth(
    archive: dict[str, Any], plan_id: str, frames: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "hospital_id": archive["hospital_id"],
        "origin_at": archive["decision_at"],
        "forecast_id": archive["forecast_id"],
        "bundle_id": archive["bundle_id"],
        "executed_plan_id": plan_id,
        "new_action_during_followup": plan_id != "no_op",
        "frames": frames,
    }


def deliver_outcome(database: Path, truth: dict[str, Any], issued_version: int) -> dict[str, Any]:
    factual = {
        k: v for k, v in truth.items() if k not in {"origin_at", "new_action_during_followup"}
    }
    factual["available_at"] = factual["frames"][-1]["available_at"]
    available = datetime.fromisoformat(factual["available_at"])
    with TestClient(create_app(latent_database=database, clock=lambda: available)) as client:
        update = client.post("/hybrid/latent/outcome", json=factual)
        update.raise_for_status()
        receipt: dict[str, Any] = update.json()
    if (
        receipt["executed_arm"] != truth["executed_plan_id"]
        or receipt["bundle_id"] != factual["bundle_id"]
        or receipt["issued_model_version"] != issued_version
        or receipt["graph_updated"] != (truth["executed_plan_id"] == "no_op")
    ):
        raise ValueError("Factual receipt did not confirm the issued exposure and version")
    return receipt


def site_cases(site: int, database_dir: Path) -> dict[str, list[dict[str, Any]]]:
    cases: dict[str, list[dict[str, Any]]] = {policy: [] for policy in POLICIES}
    version = 0
    for i, base in enumerate(shifts(site, training=False)):
        req, action = study_request(base, i)
        # Both forecasts are delivered and read back before revealing the independent observation.
        archives = {
            p: issued(req, database_dir / f"{site}-{p}.sqlite", True, use_request_plans=True)
            for p in POLICIES
        }
        if (
            archives["frozen"]["model_version"] != 0
            or archives["adaptive"]["model_version"] != version
        ):
            raise ValueError("Unexpected pre-outcome model version")
        if archives["adaptive"]["input_sha256"] != archives["frozen"]["input_sha256"]:
            raise ValueError("A paired issue received different inputs")
        plan_id = action.id if action else "no_op"
        measured = realized(req, action, 14_000_000 + site * 8 + i)
        frames = observed_frames(req, measured, timedelta(minutes=2))
        for policy, archive in archives.items():
            cases[policy].append(
                {"archive": archive, "truth": factual_truth(archive, plan_id, frames)}
            )
        receipt = deliver_outcome(
            database_dir / f"{site}-adaptive.sqlite", cases["adaptive"][-1]["truth"], version
        )
        version = receipt["model_version"]
    return cases


def summarize(windows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    summaries = {}
    per_site: dict[str, dict[str, list[Any]]] = {}
    for policy, rows in windows.items():
        sites: dict[str, list[Any]] = {}
        units: dict[str, list[dict[str, list[float]]]] = {}
        for row in rows:
            metrics = row["units"]
            sites.setdefault(row["hospital_id"], []).append(
                np.mean([v["brier"] for v in metrics.values()], axis=0)
            )
            for unit, values in metrics.items():
                units.setdefault(unit, []).append(values)
        per_site[policy] = sites
        summaries[policy] = {
            "windows": len(rows),
            "graph_versions": sorted({r["model_version"] for r in rows}),
            "distinct_bundles": len({r["bundle_id"] for r in rows}),
            "actions": dict(Counter(r["executed_plan_id"] for r in rows)),
            "site_mean_brier": np.mean(
                [np.mean(v, axis=0) for v in sites.values()], axis=0
            ).tolist(),
            "units": {
                u: {k: np.mean([v[k] for v in values], axis=0).tolist() for k in values[0]}
                for u, values in units.items()
            },
        }
    differences = []
    for site, fixed in per_site["frozen"].items():
        differences.append(np.mean(per_site["adaptive"][site], axis=0) - np.mean(fixed, axis=0))
    return {
        "data": "synthetic_development",
        "horizon_hours": 4,
        "resources": TARGETS,
        "site_count": len(differences),
        "policies": summaries,
        "paired_brier_adaptive_minus_frozen": stats(differences),
    }


def evaluate(output: Path) -> None:
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(1)
    with TemporaryDirectory(dir=output.parent) as scratch:
        root = Path(scratch)
        export = root / "evidence"
        export.mkdir()
        cases: dict[str, list[dict[str, Any]]] = {p: [] for p in POLICIES}
        for site in DEVELOPMENT_SITES:
            for policy, site_rows in site_cases(site, root).items():
                cases[policy].extend(site_rows)
        windows = {}
        for policy, records in cases.items():
            archives = export / f"{policy}-archives.jsonl"
            outcomes = export / f"{policy}-outcomes.jsonl"
            write_rows(archives, [r["archive"] for r in records])
            write_rows(outcomes, [r["truth"] for r in records])
            result = score(jsonlines(archives), jsonlines(outcomes), strict_live=True)
            windows[policy] = result["versioned_live_windows"]
            if result["scored"] != len(records) or len(windows[policy]) != len(records):
                raise ValueError("Strict scoring lost a planned decision")
        ledger = []
        for fixed, adaptive in zip(windows["frozen"], windows["adaptive"], strict=True):
            for k in (
                "hospital_id",
                "origin_at",
                "issued_at",
                "controls_sha256",
                "executed_plan_id",
            ):
                if fixed[k] != adaptive[k]:
                    raise ValueError(f"Invalid pairing on {k}")
            ledger.append({"frozen": fixed, "adaptive": adaptive})
        write_rows(export / "ledger.jsonl", ledger)
        summary = summarize(windows)
        summary["sha256"] = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(export.glob("*.jsonl"))
        }
        (export / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
        export.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="New directory for archives, factual outcomes and scores"
    )
    evaluate(parser.parse_args().output)
