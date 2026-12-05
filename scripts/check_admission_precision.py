"""Repeat the H8 decision comparison with a new forecast tape of 256 draws."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any

import torch

from scripts.evaluate_latent_residual import PRIMARY, compare, score
from scripts.latent_pretraining import dump
from scripts.latent_residual_data import DEV, WORLDS, records
from scripts.latent_residual_fit import adapt, load


def check(data: Path, models: Path) -> dict[str, Any]:
    bundle = load(models)
    sites: dict[str, dict[str, Any]] = {w: {} for w in WORLDS}
    for site in DEV:
        signatures: dict[int, bytes] = {}
        physical = None
        for w in WORLDS:
            policies = adapt(bundle, list(records(data, site, w, history=True)))
            ((req, truth),) = records(data, site, w)
            req = req.model_copy(update={"samples": 256, "seed": req.seed + 1000000})
            if physical is None:
                physical = policies["physical"].replay(req)
            rows = {}
            for name in ("physical", "linear", PRIMARY):
                p = policies[name]
                replay = physical if p.scale == 0 else p.replay(req)
                row = score(req, replay, truth, signatures)
                row["scale"] = p.scale
                rows[name] = row
            sites[w][str(site)] = rows
        print("Verified", site, flush=True)
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "horizon": "H8",
        "samples": 256,
        "seed_offset": 1000000,
        "primary": PRIMARY,
        "manifest_sha256": hashlib.sha256((models / "manifest.json").read_bytes()).hexdigest(),
        "sites": sites,
        "summary": {w: compare(list(v.values())) for w, v in sites.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    result = check(args.data, args.models)
    with args.output.open("xb") as f:
        f.write(dump(result))
