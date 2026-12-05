"""Build an offline, self-contained explorer of the synthetic regime comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from scripts.evaluate_latent_regime import CLOCKS, PANELS, world
from scripts.summarize_regime import read_sites, summarize


def compact(row: dict[str, Any]) -> dict[str, Any]:
    def changes(key: str) -> list[list[float]]:
        costs = row[key]
        return [[v - b for v, b in zip(unit, costs[0], strict=True)] for unit in costs]

    return {
        "plans": row["plans"],
        "units": row["unit_ids"],
        "pred": changes("predicted_by_unit"),
        "truth": changes("control_by_unit"),
        "review": row["flagged"],
        "observedReview": row["control_flagged"],
        "front": row["pareto"],
        "choices": [row[k] for k in ("choice", "balanced_choice", "restricted_choice")],
        "regret": row["metrics"]["regret"],
    }


def day_view(day: dict[str, Any]) -> dict[str, Any]:
    streams = {}
    for clock in CLOCKS:
        for panel in PANELS:
            d = day["decisions"][clock][panel]
            streams[clock + panel] = {
                "world": world(panel, day["day"]),
                "new": d["received_days"],
                "seen": d["estimates"]["adaptive"]["observations"],
                "last": d["estimates"]["adaptive"]["latest_end"],
                "arms": {k: [v["scale"], v["forecast"]] for k, v in d["arms"].items()},
                "reason": {k: v["reason"] for k, v in d["estimates"].items()},
            }
    return {
        "date": day["at"][:10],
        "streams": streams,
        "scores": {
            w: {k: {h: compact(r) for h, r in hs.items()} for k, hs in items.items()}
            for w, items in day["scores"].items()
        },
    }


def render(folder: Path) -> str:
    sites = read_sites(folder)
    report = summarize(folder)
    payload = {
        "results": report["results"],
        "sites": {s: [day_view(d) for d in days] for s, days in sites.items()},
    }
    data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    template = Path(__file__).with_name("regime_view.html.in").read_text(encoding="utf8")
    return template.replace("__DATA__", data.replace("<", r"\u003c"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf8") as dest:
        dest.write(render(args.results))
