"""Nowcast error when the last complete census is late on the frozen synthetic holdout."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world import learning
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, common_tape, heads, initial_state, simulate
from scripts.evaluate_latent_world import stats
from scripts.latent_flow_benchmark import make_requests, meter


def evaluate() -> dict[str, Any]:
    torch.set_num_threads(1)
    weights = heads()
    path = Path(learning.__file__).with_name("synthetic_initial.pt")
    model = learning.load_net(learning.decode_blob(path.read_bytes())["weights"])
    by_site: dict[int, dict[str, list[Array]]] = defaultdict(lambda: defaultdict(list))
    for site in range(180, 192):
        by_shift: dict[int, dict[str, list[Array]]] = defaultdict(lambda: defaultdict(list))
        for j, req in enumerate(make_requests(site, 12, 87)):
            observed, _ = meter(req, (), 1_910_000 + 31 * site + j)
            last = initial_state(req)
            for lag in (30, 60, 120):
                index = lag // 30 - 1
                data = req.model_dump(mode="json")
                issued_at = (req.origin.at + timedelta(minutes=lag)).isoformat()
                data["origin"]["at"] = issued_at
                data["origin"]["history"][-1]["available_at"] = issued_at
                data.update(plans=[], generate_plans=False)
                received = ScenarioRequest.model_validate(data)
                tape = common_tape(received, weights)
                # Only bridge outputs are scored. The following eight future
                # slots and the future context cannot affect these estimates.
                simulated = simulate(received, model, (), weights, tape)[index, :, :, :3].mean(0)
                truth = observed[index, :, :3]
                estimated = abs(simulated - truth).mean(0)
                persisted = abs(last - truth).mean(0)
                by_shift[lag]["receipt_mae"].append(estimated)
                by_shift[lag]["persistence_mae"].append(persisted)
                by_shift[lag]["paired_delta"].append(estimated - persisted)
        for lag, group in by_shift.items():
            for key, rows in group.items():
                by_site[lag][key].append(np.mean(rows, axis=0))
    return {
        "synthetic_origins": 144,
        "sites": 12,
        "units_per_site": 4,
        "targets": ["waiting_patients", "occupied_beds", "nursing_backlog_minutes"],
        "nowcast_mae": {
            str(lag): {k: stats(v) for k, v in group.items()} for lag, group in by_site.items()
        },
        "target_description": "State at reception on the synthetic half-hour grid; no new action.",
        "baseline": "Persist the last measured census through the delay.",
        "uncertainty": "Paired 95% bootstrap over 12 held-out sites.",
        "scope": "Synthetic; no sub-half-hour truth; no clinical or real-hospital calibration.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evaluate(), indent=2, allow_nan=False) + "\n")
