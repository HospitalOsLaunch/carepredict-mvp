"""Post-hoc independent controls for fixed decisions on the primary H8 comparison.

A regret difference cancels the common best-plan comparator. Equal decisions
therefore have exactly zero difference for every future. Simulate only distinct
selected plans, keep all origins in the denominator and never rerank on controls.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np

from hospitalos.latent_world.scenarios import wait_by_unit
from scripts.evaluate_intrashift import sha
from scripts.intrashift_data import PANELS, SITES, active, observed, probe
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_bed_turnover_data import CleaningMeter
from scripts.latent_flow_benchmark import meter
from scripts.latent_pretraining import dump
from scripts.latent_regime_data import PeerPressure, incoming
from scripts.latent_resource_training_data import calendar, plans
from scripts.summarize_intrashift import CONTRASTS, forecast, paired, read_sites

Row = dict[str, Any]
DRAWS_EXTRA = 128
ARMS = (
    "batch_point",
    "batch_mix",
    "interval_point",
    "interval_mix",
    "shift_point",
    "frozen",
    "linear_mix",
    "physical",
)


def compare(site: int, panel: str, item: Row) -> Row:
    t = item["tick"]
    choices = {a: forecast(item, "delayed", "H8", a)["choice"] for a in ARMS}
    selected = set(choices.values())
    costs = {}
    if len(selected) > 1:
        req = probe(site, t, observed(site, 0, panel)[:t])
        if sha(req.model_dump_json().encode()) != item["request_sha256"]:
            raise ValueError("Changed decision snapshot")
        menu = [p for p in plans(req) if p.name in selected]
        links = incoming(req)
        waits: dict[str, list[float]] = {p.name: [] for p in menu}
        for i in range(DRAWS_EXTRA):
            # Preserve the same site and episode service law. Change only the
            # draw and the independent meter seed. Reuse both across actions.
            clock = calendar(req, site, 32 + t, 1000 + i)
            seed = 1_000_000_000 + site * 10000 + t * 200 + i
            for plan in menu:
                path, _ = meter(
                    req,
                    plan.moves,
                    seed,
                    CleaningMeter(req, plan.cleaning, seed),
                    realized_hours=clock.dispatch(plan.priority)[0],
                    admission_offset=PeerPressure(links) if active(panel, t) else None,
                )
                check_conservation(req, path)
                waits[plan.name].append(float(wait_by_unit(req, path).sum()))
        costs = {k: float(np.mean(v)) for k, v in waits.items()}
    return {"panel": panel, "tick": t, "choices": choices, "mean_wait": costs}


def process(folder: Path, out: Path, site: int) -> None:
    data = (folder / f"{site}.json").read_bytes()
    key = sha(data + Path(__file__).read_bytes())
    dest = out / f"{site}.json"
    if dest.exists():
        stored = json.loads(dest.read_bytes())
        if stored["key"] != key or stored["sha256"] != sha(dump(stored["rows"])):
            raise ValueError("Different results or changed sensitivity calculation")
        return
    panels = json.loads(data)["panels"]
    rows = [compare(site, p, r) for p in PANELS[:2] for r in panels[p]["probes"]]
    dest.write_bytes(dump({"key": key, "rows": rows, "sha256": sha(dump(rows))}))


def summarize(folder: Path, out: Path) -> Row:
    read_sites(folder)
    rows = {}
    for s in SITES:
        process(folder, out, s)
        rows[s] = json.loads((out / f"{s}.json").read_bytes())["rows"]
    contrasts = {}
    for name, coeff in CONTRASTS.items():
        if not set(coeff) <= set(ARMS):
            continue
        values = []
        for site_rows in rows.values():
            delta = [
                sum(c * r["mean_wait"].get(r["choices"][a], 0.0) for a, c in coeff.items())
                for r in site_rows
            ]
            values.append(float(np.mean(delta)))
        contrasts[name] = paired(values)
    return {
        "scope": "post_hoc_fixed_choices_delayed_H8_switch",
        "draws": DRAWS_EXTRA,
        "comparisons": sum(map(len, rows.values())),
        "different": sum(bool(r["mean_wait"]) for v in rows.values() for r in v),
        "paths": DRAWS_EXTRA * sum(len(r["mean_wait"]) for v in rows.values() for r in v),
        "contrasts": contrasts,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sites", type=int, nargs="+", choices=SITES)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.sites:
        for s in args.sites:
            process(args.results, args.output, s)
    else:
        (args.output / "summary.json").write_bytes(dump(summarize(args.results, args.output)))
