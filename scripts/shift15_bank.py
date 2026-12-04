"""Freeze paired forecasts independently of all evaluation outcomes."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.shift15_menu import menu
from scripts.shift15_paths import forecast
from scripts.shift15_world import SITES, SMOKE, request

# This experiment compares policies with the same frozen synthetic bundle.
MODEL_SHA256 = "8d7add238071b203bd86d4e112bd61ea21e569262b162da70d98cbdf7854311d"


def key(req: ScenarioRequest, plans: list[Plan]) -> str:
    data = [req.model_dump(mode="json"), [asdict(p) for p in plans]]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    models = Models.open(args.models)
    if models.key != MODEL_SHA256:
        raise ValueError("Expected the frozen MAIN-H4-10 bundle")
    for site in [SMOKE] if args.smoke else list(SITES):
        req = request(site)
        plans = menu(req)
        path = args.output / f"{site}.npz"
        with path.open("xb") as f:
            np.savez_compressed(
                f, model=models.key, key=key(req, plans), paths=forecast(req, models, plans)
            )
        print(site, len(plans), flush=True)


if __name__ == "__main__":
    main()
