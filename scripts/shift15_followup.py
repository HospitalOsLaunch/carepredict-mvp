"""Post hoc repeat on the two sites with actions. New draws, unchanged policies.

This conditions on the sites selected by the primary results. It measures
simulation variability there, never transfer to new sites. Draws 1000..1255
were specified before the repeat. Compare active paths and abstention together.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from scripts.shift15_experiment import digest, load, run, save
from scripts.shift15_paths import check_prefix
from scripts.shift15_policy import REGIMES, Row
from scripts.shift15_world import request, truth

SITES = (15113, 15122)
DRAWS = range(1000, 1256)


def measures(rows: list[Row]) -> Row:
    active = [r for r in rows if r["final"]]
    changes = [r for r in rows if r["changed_at"] is not None]
    delta = np.array([r["delta"] for r in rows])
    loss = delta.max(-1) > 60
    success = (delta.sum(-1) < 0) & ~loss
    return {
        "n": len(rows),
        "actions": len(active),
        "changes": len(changes),
        "successes": int(success.sum()),
        "severe": int(loss.sum()),
        "gain": float(-delta.sum(-1).mean()),
        "mean_delta": delta.mean(0).tolist(),
        "success_given_action": float(success.sum() / len(active)) if active else None,
        "severe_given_action": float(loss.sum() / len(active)) if active else None,
    }


def repeat(bank: Path, site: int) -> Row:
    planner = load(bank, site)
    req = request(site)
    rows = []
    for draw in DRAWS:
        paths = truth(req, site, planner.plans, draw)
        check_prefix(planner.plans, paths)
        for name, world in zip(REGIMES, paths, strict=True):
            for end in (8, 16):
                for policy in ("robust", "adaptive"):
                    result = run(planner, world, end, policy)
                    trace = result.pop("trace")
                    step = trace[result["changed_at"] or 0]
                    rows.append(
                        {
                            "draw": draw,
                            "regime": name,
                            **result,
                            "forecast_at_action": step if result["final"] else None,
                        }
                    )
    cells = {
        h: {
            g: {
                p: measures(
                    [r for r in rows if (r["horizon"], r["regime"], r["policy"]) == (h, g, p)]
                )
                for p in ("robust", "adaptive")
            }
            for g in REGIMES
        }
        for h in ("H4", "H8")
    }
    return {"bank_sha256": digest(bank / f"{site}.npz"), "cells": cells, "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = {}
    for site in SITES:
        result[site] = repeat(args.bank, site)
        print("Repeated", site, flush=True)
    save(
        args.output, {"scope": "post_hoc_selected_synthetic_sites", "G2": "NO_GO", "sites": result}
    )


if __name__ == "__main__":
    main()
