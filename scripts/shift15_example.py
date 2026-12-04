"""Export the observed journal of one adaptive synthetic path and verify every decision."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path
from typing import Literal

from scripts.shift15_bank import key
from scripts.shift15_experiment import digest, load, run
from scripts.shift15_policy import REGIMES
from scripts.shift15_replay import Journal, Reading, Review, Stock, replay
from scripts.shift15_world import request, truth


def export(
    bank: Path, site: int, draw: int, regime: str, horizon: Literal["H4", "H8"], output: Path
) -> None:
    req = request(site)
    planner = load(bank, site)
    world = truth(req, site, planner.plans, draw)[REGIMES.index(regime)]
    end = 8 if horizon == "H4" else 16
    row = run(planner, world, end, "adaptive")
    reviews: list[Review] = []
    for t in range(end):
        at = req.origin.at + timedelta(minutes=30 * t)
        receipts = []
        if t:
            # Read only the branch actually active during the completed interval.
            path = world[row["trace"][t - 1]["index"], t - 1]
            units = {
                u: Stock(
                    waiting=int(v[0]),
                    occupied=int(v[1]),
                    backlog_minutes=float(v[2]),
                    blocked=int(v[6]),
                )
                for u, v in zip(planner.units, path, strict=True)
            }
            receipts.append(Reading(ended_at=at, received_at=at, units=units))
        reviews.append(Review(at=at, suspended=False, alerts=[], receipts=receipts))
    log = Journal(
        site=site,
        origin_key=key(req, planner.plans),
        bank_sha256=digest(bank / f"{site}.npz"),
        horizon=horizon,
        reviews=reviews,
    )
    text = log.model_dump_json(indent=2)
    result = replay(planner, Journal.model_validate_json(text))
    for a, b in zip(result["trace"], row["trace"], strict=True):
        if {k: v for k, v in a.items() if k != "at"} != b:
            raise ValueError("Observation-only replay differs from experiment")
    output.mkdir(parents=True, exist_ok=False)
    (output / "journal.json").write_text(text + "\n")
    (output / "expected.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    )
    (output / "control.json").write_text(
        json.dumps({"regime": regime, "draw": draw, "delta": row["delta"]}) + "\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--site", type=int, required=True)
    parser.add_argument("--draw", type=int, required=True)
    parser.add_argument("--regime", choices=REGIMES, required=True)
    parser.add_argument("--horizon", choices=["H4", "H8"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    a = parser.parse_args()
    export(a.bank, a.site, a.draw, a.regime, a.horizon, a.output)


if __name__ == "__main__":
    main()
