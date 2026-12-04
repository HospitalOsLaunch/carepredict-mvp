"""Build an offline French explorer from the verified intrashift comparison."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from scripts.evaluate_intrashift import ARMS, CLOCKS, HORIZONS
from scripts.intrashift_data import SWITCH
from scripts.summarize_intrashift import read_sites

Row = dict[str, Any]


def compact(probe: Row) -> Row:
    # Keep full precision and the original ranking for numerical ties.
    keys = list(probe["predictions"])
    forecasts = []
    for key in keys:
        pair = {}
        for horizon, row in probe["predictions"][key].items():
            names = row["plans"]
            pair[horizon] = {
                "by_unit": row["predicted_by_unit"],
                "order": sorted(range(len(names)), key=lambda j: sum(row["predicted_by_unit"][j])),
                "first": names.index(row["choice"]),
                "restricted": names.index(row["restricted_choice"]),
                "front": [names.index(p) for p in row["pareto"]],
                "flagged": row["flagged"],
                "probability_worse": row["probability_worse"],
                "probability_best": row["probability_best"],
                "lo": row["total_p10"],
                "hi": row["total_p90"],
                "regret": row["metrics"]["regret"],
            }
        forecasts.append(pair)
    first = probe["predictions"][keys[0]]["H8"]
    return {
        "units": first["unit_ids"],
        "names": first["plans"],
        "forecasts": forecasts,
        "refs": {
            c: {a: keys.index(k) for a, k in r.items()} for c, r in probe["references"].items()
        },
        "truth": probe["truth"],
    }


def panel_view(panel: Row) -> Row:
    return {
        "probes": {p["tick"]: compact(p) for p in panel["probes"]},
        "streams": {
            c: [
                {
                    "new": r["new"],
                    "used": r["used"],
                    "pending": r["pending"],
                    "at": r["at"],
                    "weights": r["weights"],
                    "posterior": {k: v["posterior"] for k, v in r["states"].items()},
                }
                for r in rows
            ]
            for c, rows in panel["streams"].items()
        },
    }


def overview(sites: dict[int, Row], summary: Row) -> Row:
    # Reject a stale summary silently paired with a different set of replays.
    result: Row = {}
    for c in CLOCKS:
        result[c] = {}
        for h in HORIZONS:
            group = summary["results"][c][h]["switch"]
            for arm in ARMS:
                regrets = [
                    p["predictions"][p["references"][c][arm]][h]["metrics"]["regret"]
                    for panels in sites.values()
                    for k in ("off_on", "on_off")
                    for p in panels[k]["probes"]
                ]
                if not math.isclose(
                    sum(regrets) / len(regrets),
                    group["means"][arm]["regret"],
                    rel_tol=1e-10,
                    abs_tol=1e-10,
                ):
                    raise ValueError("Summary does not match the replay cohort")
            result[c][h] = {
                "means": group["means"],
                "contrast": group["contrasts"]["combined_vs_frozen"]["regret"],
                "effects": {
                    k: group["contrasts"][k]["regret"]
                    for k in ("timing_at_point", "mix_at_batch", "both", "combined_vs_shift")
                },
                "response": {
                    k: summary["results"][c]["adaptation"]["interval"][k]
                    for k in ("off_on", "on_off", "always_off", "always_on")
                },
            }
    return result


def render(folder: Path, summary: Row) -> str:
    if (
        summary["protocol_sha256"]
        != hashlib.sha256((folder / "protocol.json").read_bytes()).hexdigest()
    ):
        raise ValueError("Summary and results refer to different protocols")
    sites = read_sites(folder)
    payload = {
        "switch": SWITCH,
        "checks": list(summary["proposed_checks"].values()),
        "overview": overview(sites, summary),
        "sites": {
            i: {k: panel_view(panel) for k, panel in panels.items()} for i, panels in sites.items()
        },
    }
    data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    template = Path(__file__).with_name("intrashift_view.html.in").read_text(encoding="utf8")
    return template.replace("__DATA__", data.replace("<", r"\u003c"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    html = render(args.results, json.loads(args.summary.read_bytes()))
    with args.output.open("x", encoding="utf8") as dest:
        dest.write(html)
