"""Export only the received measurements of a calibrated synthetic policy path."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path

from scripts.shift15_experiment import digest, save
from scripts.shift16_experiment import Episode, World, bundle, frozen
from scripts.shift16_policy import REGIMES, Policy
from scripts.shift16_replay import Journal, Receipt, Review, Unit, origin_key, replay
from scripts.shift16_world import request


def export(
    models: Path, maps_path: Path, site: int, draw: int, regime: str, end: int, output: Path
) -> None:
    maps = frozen(maps_path)
    req = request(site)
    policy = Policy(req, bundle(models))
    world = World(site, draw, policy)
    g = REGIMES.index(regime)
    e = Episode(world, g, end, "calibrated")
    reviews = []
    for t in range(end):
        at = req.origin.at + timedelta(minutes=30 * t)
        receipts = []
        if t:
            row = world.paths[e.current][g, t - 1]
            wards = {
                u: Unit(
                    waiting=int(v[0]),
                    occupied=int(v[1]),
                    workload=float(v[2]),
                    arrivals=int(v[3]),
                    admitted=int(v[4]),
                    exits=int(v[5]),
                    blocked=int(v[6]),
                    ready=int(v[7]),
                )
                for u, v in zip(policy.units, row, strict=True)
            }
            receipts.append(Receipt(ended_at=at, received_at=at, wards=wards))
        reviews.append(Review(at=at, suspended=False, alerts=[], receipts=receipts))
        e.advance(e.propose(), maps[str(end)][str(t)]["gate"])
    actual = e.finish(maps[str(end)])
    if end not in (8, 16):
        raise ValueError("Invalid end")
    log = Journal(
        site=site,
        end=8 if end == 8 else 16,
        origin_sha256=origin_key(site),
        maps_sha256=digest(maps_path),
        reviews=reviews,
    )
    text = log.model_dump_json(indent=2)
    result = replay(Policy(req, bundle(models)), maps, Journal.model_validate_json(text))
    for a, b in zip(result["trace"], actual["trace"], strict=True):
        for k, v in a.items():
            if k == "outlook":
                if any(b[k][j] != x for j, x in v.items()):
                    raise ValueError("Outlook mismatch")
            elif k != "at" and b[k] != v:
                raise ValueError("Decision mismatch")
    output.mkdir(parents=True, exist_ok=False)
    (output / "journal.json").write_text(text + "\n")
    (output / "expected.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    )
    save(output / "control.json", actual)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "maps", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--site", type=int, required=True)
    p.add_argument("--draw", type=int, required=True)
    p.add_argument("--regime", choices=REGIMES, required=True)
    p.add_argument("--end", type=int, choices=(8, 16), required=True)
    a = p.parse_args()
    export(a.models, a.maps, a.site, a.draw, a.regime, a.end, a.output)


if __name__ == "__main__":
    main()
