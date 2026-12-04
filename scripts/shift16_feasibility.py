"""Optimistic, retrospective menu diagnostic on separate synthetic control draws.

Only immediate plans are compared. Every narrow option is also present, on
the exact same tapes, in the wide menu. Counting options on the outcomes
used to screen them is descriptive only. No policy reads these results.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.latent_resource_training_data import Plan
from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS
from scripts.shift15_experiment import save
from scripts.shift15_policy import REGIMES, Row, costs
from scripts.shift16_menu import Menu
from scripts.shift16_world import TEST, request, truth

DRAWS = range(1000, 1032)
HORIZONS = {"H4": 8, "H8": 16}
WIDTHS = ("narrow", "wide")
COUNTS = ("options", "positive", "positive_limited", "eligible")


def screen(delta: Array, names: list[str]) -> Row:
    """Input [draw, regime, active plan, unit] relative to maintenance."""
    if (
        delta.ndim != 4
        or not len(delta)
        or delta.shape[1:] != (3, len(names), 3)
        or not names
        or len(names) != len(set(names))
        or not np.isfinite(delta).all()
    ):
        raise ValueError("Require finite paired controls and unique active plans")
    gain = -delta.sum(-1)
    severe = delta.max(-1) > LOSS_MINUTES
    success = ((gain > 0) & ~severe).mean(0)
    positive = gain.mean(0) > 0
    limited = positive & (severe.mean(0) <= MAX_LOSS)
    eligible = limited & (success >= MIN_SUCCESS)
    result = {}
    for key, indices in [("all", [0, 1, 2]), *((name, [i]) for i, name in enumerate(REGIMES))]:
        keep = limited[indices].all(0)
        ok = eligible[indices].all(0)
        result[key] = {
            "options": len(names),
            "positive": int(positive[indices].all(0).sum()),
            "positive_limited": int(keep.sum()),
            "eligible": int(ok.sum()),
            "best_min_success": float(success[indices][:, keep].min(0).max())
            if keep.any()
            else None,
            "eligible_plans": [n for n, passed in zip(names, ok, strict=True) if passed],
        }
    return result


def site_rows(site: int, draws: range) -> Row:
    req = request(site)
    menu = Menu(req)
    narrow = menu.options(Plan("no_op"), 0, False)
    wide = menu.options(Plan("no_op"), 0, True)
    if wide[: len(narrow)] != narrow or narrow[0] != Plan("no_op"):
        raise ValueError("Menus must be nested with maintenance first")
    pairs: dict[str, list[Array]] = {h: [] for h in HORIZONS}
    for draw in draws:
        world = truth(req, site, wide, draw)
        for horizon, end in HORIZONS.items():
            c = costs(world, end)
            pairs[horizon].append(c[:, 1:] - c[:, :1])
    rows: Row = {}
    for horizon, values in pairs.items():
        delta = np.stack(values)
        rows[horizon] = {
            width: screen(delta[:, :, : len(plans) - 1], [p.name for p in plans[1:]])
            for width, plans in zip(WIDTHS, (narrow, wide), strict=True)
        }
    return rows


def aggregate(sites: dict[int, Row]) -> Row:
    if not sites:
        raise ValueError("Empty diagnostic")
    summary: Row = {}
    for h in HORIZONS:
        summary[h] = {}
        for width in WIDTHS:
            regimes = {}
            for regime in ("all", *REGIMES):
                cells = [s[h][width][regime] for s in sites.values()]
                best = [c["best_min_success"] for c in cells if c["best_min_success"] is not None]
                regimes[regime] = {
                    "sites": {k: sum(c[k] > 0 for c in cells) for k in COUNTS},
                    "plans": {k: sum(c[k] for c in cells) for k in COUNTS},
                    "best_min_success": max(best, default=None),
                }
            summary[h][width] = regimes
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    sites = {}
    for site in TEST:
        sites[site] = site_rows(site, DRAWS)
        print("Diagnostic", site, flush=True)
    save(
        args.output,
        {
            "scope": "synthetic_retrospective_immediate_only",
            "G2": "NO_GO",
            "draws": list(DRAWS),
            "max_loss": MAX_LOSS,
            "min_success": MIN_SUCCESS,
            "loss_minutes": LOSS_MINUTES,
            "summary": aggregate(sites),
            "sites": sites,
        },
    )


if __name__ == "__main__":
    main()
