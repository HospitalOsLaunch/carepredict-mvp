"""Supplementary calibration and local timing checks for MAIN-H4-09, without fitting."""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenarios import Array
from scripts.evaluate_latent_resource_graph import Arm, arms, ordered, short
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import dump
from scripts.latent_resource_graph_fit import SEEDS, restore
from scripts.latent_resource_training_data import DEV, KINDS, read, request


def reliability(predicted: Array, frequency: Array, weights: Array) -> dict[str, Any]:
    """Reliability of forecast probabilities against independent empirical frequencies."""
    if not (predicted.shape == frequency.shape == weights.shape) or not (
        np.all((predicted >= 0) & (predicted <= 1))
        and np.all((frequency >= 0) & (frequency <= 1))
        and np.all(weights > 0)
    ):
        raise ValueError("Invalid reliability inputs")
    weights = weights / weights.sum()
    bin_id = np.minimum(9, (10 * predicted).astype(int))
    rows = []
    gap = 0.0
    for i in range(10):
        mask = bin_id == i
        mass = float(weights[mask].sum())
        if not mass:
            continue
        p = float(np.average(predicted[mask], weights=weights[mask]))
        y = float(np.average(frequency[mask], weights=weights[mask]))
        gap += mass * abs(p - y)
        rows.append({"bin": i, "mass": mass, "predicted": p, "observed": y})
    return {"mean_absolute_bin_gap": gap, "bins": rows}


def calibration(data: Path, models: Path) -> dict[str, Any]:
    arm = Arm(*restore(models, f"resources-{SEEDS[0]}"))
    sites = []
    for site in DEV:
        req = request(site)
        _, risk = read(data, site, 0, req)
        replay = arm.replay(req)
        rows = ordered(req, replay)
        for row in rows:
            check_conservation(req, np.swapaxes(np.asarray(row["examples"]), 0, 1))
        graph = replay["experimental_resource_graph"]["plans"]
        physical = np.asarray(
            [
                [
                    [t["resources"][k]["probability_none_usable"] for k in KINDS]
                    for t in r["dispatch"]["resource_steps"]
                ]
                for r in rows
            ]
        )
        neural = np.asarray([graph[r["id"]]["auxiliary_none_usable_transport_smr"] for r in rows])
        sites.append(np.stack((risk.mean(0), physical, neural), axis=-1))
    result: dict[str, Any] = {}
    for h in (4, 8):
        # Equal site weights, then uniform over plans and times within each site.
        values = np.concatenate([s[:, : 2 * h].reshape(-1, 2, 3) for s in sites])
        weights = np.concatenate([np.full(len(s) * 2 * h, 1 / (len(s) * 2 * h)) for s in sites])
        result[f"H{h}"] = {
            kind: {
                name: reliability(values[:, j, i], values[:, j, 0], weights)
                for i, name in enumerate(("physical", "neural"), 1)
            }
            for j, kind in enumerate(KINDS)
        }
    return result


def timing(models: Path, previous: Path, reference: Path) -> dict[str, Any]:
    req = short(request(9303))
    variants = arms(models, previous, reference)
    names = ["main", "refit", f"resources-{SEEDS[0]}"]
    times: dict[str, list[float]] = {name: [] for name in names}
    # Rotate first position. Discard three complete warm-up rounds.
    for i in range(33):
        for name in names[i % 3 :] + names[: i % 3]:
            start = time.perf_counter()
            variants[name].replay(req)
            elapsed = (time.perf_counter() - start) * 1000
            if i >= 3:
                times[name].append(elapsed)
    return {
        name: {"p50_ms": float(np.median(t)), "p95_ms": float(np.percentile(t, 95)), "ms": t}
        for name, t in times.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "previous", "reference", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "calibration": calibration(args.data, args.models),
        "local_engine_H4_site_9303": timing(args.models, args.previous, args.reference),
    }
    with args.output.open("xb") as f:
        f.write(dump(report))
