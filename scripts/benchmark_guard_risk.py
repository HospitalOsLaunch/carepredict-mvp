"""CPU microbenchmark on an existing synthetic development site, without retraining."""

from __future__ import annotations

import argparse
import json
from statistics import median
from time import perf_counter
from typing import Any

import numpy as np

from hospitalos.latent_world.guard_comparison import issued, menu, waits
from hospitalos.latent_world.scenarios import explore, heads, unit_wait_effects
from scripts.latent_bed_turnover_benchmark import graph
from scripts.selection_data import TRAIN, origin


def timing(samples: int, repeats: int) -> dict[str, Any]:
    """Charge all local summaries to diagnostics and omit H4-17's non-simulation cost.

    This deliberately overstates the additional arithmetic. The ratio does not
    measure network, serialisation, browser or concurrent serving time.
    """
    if not 8 <= samples <= 256 or repeats < 1:
        raise ValueError("Require 8..256 samples and at least one measured repetition")
    req = origin(TRAIN[0], 0).model_copy(update={"generate_plans": True, "samples": samples})
    model, weights = graph(), heads()
    packet = explore(req, model, 0, weights)
    packet["issued_at"] = req.origin.at.isoformat()
    options = menu(req, packet)
    selected = next(p for p in packet["plans"] if p["id"] == packet["selected_plan"])
    refs = (0, options.index(issued(selected)))
    m = (len(options) - 1) * len(req.origin.wards) * len(set(refs))
    check = req.model_copy(update={"seed": (req.seed + 104729) % 2**31})
    physical_ms: list[float] = []
    summaries_ms: list[float] = []
    for iteration in range(repeats + 1):
        start = perf_counter()
        waits(req, model, weights, options)
        values = waits(check, model, weights, options)
        mid = perf_counter()
        # Include both tabs even if the engine maintains and the family deduplicates.
        for i, value in enumerate(values):
            for j in refs:
                unit_wait_effects(req, value - values[j], risk_comparisons=m, same_plan=i == j)
        stop = perf_counter()
        if iteration:
            physical_ms.append(1000 * (mid - start))
            summaries_ms.append(1000 * (stop - mid))
    physical = float(np.quantile(physical_ms, 0.95))
    summaries = float(np.quantile(summaries_ms, 0.95))
    return {
        "site": TRAIN[0],
        "hours": req.horizon_hours,
        "samples": req.samples,
        "options": len(options),
        "units": len(req.origin.wards),
        "comparisons": m,
        "repeats_after_warmup": repeats,
        "two_physical_series_median_ms": median(physical_ms),
        "two_physical_series_p95_ms": physical,
        "all_unit_summaries_median_ms": median(summaries_ms),
        "all_unit_summaries_p95_ms": summaries,
        "p95_ratio_percent": 100 * summaries / physical,
        "paired_ratio_p95_percent": float(
            np.quantile(100 * np.array(summaries_ms) / np.array(physical_ms), 0.95)
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=64)
    parser.add_argument("--repeats", type=int, default=30)
    args = parser.parse_args()
    print(json.dumps(timing(args.samples, args.repeats), indent=2))
