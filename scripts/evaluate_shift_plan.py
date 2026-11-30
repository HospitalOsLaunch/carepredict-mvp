"""Development replay of recorded shift decisions against a simple dispatch rule."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest, ShiftPlan
from scripts.evaluate_latent_issued_plans import issued, outcome
from scripts.latent_bed_turnover_data import shifts


def evaluate(directory: Path) -> dict[str, Any]:
    site_gains = []
    total = changed = rule_changed = disagreements = worse = rule_worse = 0
    for site in range(9060, 9068):
        gains = []
        for index, req in enumerate(shifts(site)):
            at = req.origin.at
            units = [w.id for w in req.origin.wards]
            planned = (site + index) % 2
            # Alternate the recorded priority before seeing any model output.
            shift = ShiftPlan(
                recorded_at=at,
                start_at=at + timedelta(minutes=30),
                end_at=at + timedelta(hours=2),
                planned_unit_id=units[planned],
                alternative_unit_id=units[1 - planned],
            )
            req = ScenarioRequest.model_validate(
                {
                    **req.model_dump(),
                    "plans": [],
                    "generate_plans": False,
                    "shift_plan": shift,
                }
            )
            archive = issued(req, directory / f"{site}.sqlite", True, use_request_plans=True)
            chosen = archive["selected_plan"]
            rule = archive["shift_plan"]["rule_plan_id"]
            seed = 90_000_000 + site * 128 + index * 8
            waits = {}
            for arm in archive["plans"]:
                controls = Candidate(id=arm["id"], cleaning_priority=arm["cleaning_priority"])
                waits[arm["id"]] = outcome(req, controls, seed)
            delta = waits[chosen] - waits["no_op"]
            rule_delta = waits[rule] - waits["no_op"]
            gains.append([-float(delta.sum()), float((rule_delta - delta).sum())])
            total += 1
            changed += chosen == "shift-change"
            rule_changed += rule == "shift-change"
            disagreements += chosen != rule
            worse += bool(np.any(delta > 0))
            rule_worse += bool(np.any(rule_delta > 0))
        site_gains.append(np.mean(gains, axis=0))
    per_site = np.stack(site_gains)
    draws = np.random.default_rng(23761).integers(0, len(per_site), (3000, len(per_site)))
    intervals = np.quantile(per_site[draws].mean(axis=1), [0.025, 0.975], axis=0)
    return {
        "development_sites": len(per_site),
        "shifts": total,
        "paired_evaluation_futures": 4,
        "model_changes": changed,
        "rule_changes": rule_changed,
        "different_choices": disagreements,
        "shifts_with_any_ward_worse_than_recorded": {"model": worse, "rule": rule_worse},
        "patient_minutes_saved_per_shift": {
            name: {
                "mean": float(per_site[:, i].mean()),
                "site_bootstrap_95": intervals[:, i].tolist(),
            }
            for i, name in enumerate(("versus_recorded", "versus_rule"))
        },
    }


if __name__ == "__main__":
    torch.set_num_threads(1)
    with TemporaryDirectory() as tmp:
        print(json.dumps(evaluate(Path(tmp)), indent=2, allow_nan=False))
