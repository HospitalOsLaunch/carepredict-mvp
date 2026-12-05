"""Retrospective decomposition of failures on the immediate menu only.

Each row describes one site. Selecting and measuring on the same control
draws is optimistic. These results cannot be used to select a live plan.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS
from scripts.shift14_plans import menu
from scripts.shift15_experiment import save
from scripts.shift15_policy import REGIMES, Row, costs
from scripts.shift15_world import SITES, request, truth


def diagnose(delta: Array) -> Row:
    # [draw, regime, non-maintenance plan, ward]
    gain = -delta.sum(-1)
    loss = delta.max(-1) > LOSS_MINUTES
    success = ((gain > 0) & ~loss).mean(0)
    positive = gain.mean(0) > 0
    limited = loss.mean(0) <= MAX_LOSS
    ok = positive & limited & (success >= MIN_SUCCESS)
    admissible = (positive & limited).all(0)
    return {
        "by_regime": {name: int(mask.sum()) for name, mask in zip(REGIMES, ok, strict=True)},
        "each_regime_has_an_option": bool(ok.any(1).all()),
        "positive_all": int(positive.all(0).sum()),
        "positive_and_limited_all": int(admissible.sum()),
        "success_all": int((success >= MIN_SUCCESS).all(0).sum()),
        "all_criteria": int(ok.all(0).sum()),
        "best_min_success_among_positive_limited": float(success[:, admissible].min(0).max())
        if admissible.any()
        else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for site in SITES:
        req = request(site)
        plans = menu(req)
        totals: dict[int, list[Array]] = {8: [], 16: []}
        for draw in range(32):
            world = truth(req, site, plans, draw)
            for end, series in totals.items():
                c = costs(world, end)
                series.append(c[:, 1:] - c[:, :1])
        for end, series in totals.items():
            rows.append({"site": site, "horizon": f"H{end // 2}", **diagnose(np.stack(series))})
    save(args.output, {"scope": "post_hoc_immediate_controls", "G2": "NO_GO", "rows": rows})


if __name__ == "__main__":
    main()
