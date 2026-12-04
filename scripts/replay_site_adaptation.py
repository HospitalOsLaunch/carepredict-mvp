"""Persist one completed synthetic shift or replay a decision from its as-of history."""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import Ledger
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models


def run(
    models: Models, ledger: Ledger, request: ScenarioRequest, observation: dict[str, Any] | None
) -> dict[str, Any]:
    if observation is None:
        return models.decide(ledger, request).replay(request)
    if set(observation) != {"executed", "released", "recorded", "path"}:
        raise ValueError(
            "Supply exactly one executed plan, its observed path and availability times"
        )
    evidence = models.evidence(
        request,
        np.asarray(observation["path"], dtype=float),
        executed=observation["executed"],
        released=datetime.fromisoformat(observation["released"]),
        recorded=datetime.fromisoformat(observation["recorded"]),
    )
    return {
        "added": ledger.append(evidence),
        "source": evidence.source,
        "site": evidence.site,
        "opportunities": evidence.trials,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("models", "ledger", "request"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument(
        "--observe", type=Path, help="Record a dated factual path instead of forecasting"
    )
    args = parser.parse_args()
    torch.set_num_threads(1)
    req = ScenarioRequest.model_validate_json(args.request.read_bytes())
    obs = json.loads(args.observe.read_bytes()) if args.observe else None
    if args.observe is not None and not isinstance(obs, dict):
        parser.error("Require a factual observation object")
    with closing(Ledger(args.ledger)) as db:
        print(dump(run(Models.open(args.models), db, req, obs)).decode(), end="")
