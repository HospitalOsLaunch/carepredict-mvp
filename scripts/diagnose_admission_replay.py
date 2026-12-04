"""Secondary MAIN-H4-10 diagnostics. No selection or fitting on scored outcomes."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.learning import load_net, model_payload
from scripts.evaluate_latent_residual import HORIZONS, PRIMARY, score
from scripts.evaluate_latent_resource_graph import Arm, prefix, short
from scripts.latent_pretraining import GRAPH, HEADS, dump
from scripts.latent_residual_data import DEV, WORLDS, records
from scripts.latent_residual_fit import adapt, load
from scripts.latent_resource_graph_fit import restore


def shifted(pred: dict[str, Any], target: dict[str, Any]) -> dict[str, float]:
    """Evaluate the frozen ranking when the historical mechanism stops or starts."""
    if pred["plans"] != target["plans"]:
        raise ValueError("Different action menus across mechanisms")
    p = np.asarray(pred["predicted_by_unit"])
    y = np.asarray(target["control_by_unit"])
    j = pred["plans"].index(pred["choice"])
    total = y.sum(axis=1)
    return {
        "effect_mae": float(np.abs((p - p[0]) - (y - y[0]))[1:].mean()),
        "regret": float(total[j] - total.min()),
        "worst_unit_change": float((y[j] - y[0]).max()),
    }


def timing(data: Path, models: Path) -> dict[str, Any]:
    site = DEV.start
    bundle = load(models)
    ((req, _),) = records(data, site, "coupled")
    req = short(req)
    policies = adapt(bundle, list(records(data, site, "coupled", history=True)))
    names = ["physical", PRIMARY, "linear"]
    times: dict[str, list[float]] = {k: [] for k in names}
    for i in range(33):
        for name in names[i % 3 :] + names[: i % 3]:
            start = time.perf_counter()
            policies[name].replay(req)
            elapsed = 1000 * (time.perf_counter() - start)
            if i >= 3:
                times[name].append(elapsed)
    return {
        k: {
            "scale": policies[k].scale,
            "median_ms": float(np.median(t)),
            "p95_ms": float(np.percentile(t, 95)),
            "ms": t,
        }
        for k, t in times.items()
    }


def diagnose(
    data: Path, models: Path, report: Path, parent: Path, reference: Path
) -> dict[str, Any]:
    main = json.loads(report.read_bytes())
    if (
        main["manifest_sha256"]
        != hashlib.sha256((models / "manifest.json").read_bytes()).hexdigest()
    ):
        raise ValueError("Different primary run")
    a = Arm(
        load_net(model_payload((reference / GRAPH).read_bytes())["weights"]),
        json.loads((reference / HEADS).read_bytes()),
        mode="work_only",
    )
    b = Arm(*restore(parent, "resources-409"))
    results: dict[str, Any] = {w: {h: {} for h in HORIZONS} for w in WORLDS}
    for site in DEV:
        signatures: dict[int, bytes] = {}
        for world, old in zip(WORLDS, reversed(WORLDS), strict=True):
            ((req, truth),) = records(data, site, world)
            brief = short(req)
            for name, arm in (("main", a), ("H4-09", b)):
                x, y = arm.replay(brief), arm.replay(req)
                prefix(req, x, y)
                for h, r, replay in (("H4", brief, x), ("H8", req, y)):
                    row = score(r, replay, truth, signatures)
                    results[world][h].setdefault(name, []).append(
                        {
                            k: row["metrics"][k]
                            for k in ("effect_mae", "regret", "worst_unit_change")
                        }
                    )
            for h in HORIZONS:
                target = main["sites"][world][str(site)][h][PRIMARY]
                stale = main["sites"][old][str(site)][h][PRIMARY]
                results[world][h].setdefault("opposite_history", []).append(shifted(stale, target))
        print("Compared", site, flush=True)
    means = {
        w: {
            h: {
                name: {k: float(np.mean([v[k] for v in rows])) for k in rows[0]}
                for name, rows in variants.items()
            }
            for h, variants in horizons.items()
        }
        for w, horizons in results.items()
    }
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "site_order": list(DEV),
        "means": means,
        "sites": results,
        "timing_H4_coupled_10300": timing(data, models),
        "sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (report, parent / "resources-409.pt", reference / GRAPH, reference / HEADS)
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "report", "parent", "reference", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    result = diagnose(args.data, args.models, args.report, args.parent, args.reference)
    with args.output.open("xb") as f:
        f.write(dump(result))
