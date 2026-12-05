"""Train, freeze, calibrate, issue and only then score synthetic model selection."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts import selection_gate as gate
from scripts import selection_risk as risk
from scripts.adaptive_replay import (
    HORIZONS,
    VERSION,
    code,
    decide,
    freeze,
    load_selector,
    read,
    validate_snapshot,
)
from scripts.evaluate_latent_resource_graph import short
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import plans
from scripts.selection_data import (
    CAL,
    DRAWS,
    SITES,
    STRESS,
    TEST,
    TICKS,
    TRAIN,
    WARM,
    available_at,
    controls,
    describe,
    file_for,
    origin,
    split,
)
from scripts.selection_pool import EXPERTS, Pool, View
from scripts.selection_scores import controls_summary, score
from scripts.selection_snapshots import manifest, sha, snapshots

Row = dict[str, Any]


def check_design() -> None:
    if len(set(SITES)) != len(SITES) or tuple(TICKS) != risk.TICKS or DRAWS != risk.DRAWS:
        raise ValueError("Overlapping cohorts or incompatible calibration design")
    for earlier, later in ((TRAIN, CAL), (CAL, TEST), (CAL, STRESS)):
        if max(map(available_at, earlier)) >= min(origin(s, -WARM).origin.at for s in later):
            raise ValueError("Earlier controls must be released before next cohort warm-up")


def outcomes(folder: Path, site: int, tick: int, req: ScenarioRequest) -> dict[str, Array]:
    paths = controls(folder, site, tick, req)
    result = {}
    for h, r in (("H4", short(req)), ("H8", req)):
        result[h] = np.stack(
            [wait_by_unit(r, p[: r.steps]) for p in paths.transpose(1, 2, 0, 3, 4)], axis=1
        )
    return result


def cohort(
    sites: range, models: Models, pools: Path
) -> Iterator[tuple[int, int, ScenarioRequest, Pool]]:
    for s in sites:
        for t, req, pool in snapshots(s, models, pools):
            if req.origin.at != datetime.fromisoformat(pool.info["at"]) or pool.view(
                "H8"
            ).names != [p.name for p in plans(req)]:
                raise ValueError("As-of decision or plan ordering changed")
            yield s, t, req, pool


def hashes(folder: Path, pools: Path, sites: range) -> Row:
    return {
        f"{s}-{t}": {
            "controls": sha(file_for(folder, s, t).read_bytes()),
            "pool": sha((pools / f"{s}-{t}.npz").read_bytes()),
        }
        for s in sites
        for t in TICKS
    }


def train(data: Path, pools: Path, models: Models) -> Row:
    rows: dict[str, list[tuple[View, Array]]] = {h: [] for h in HORIZONS}
    for site, tick, req, pool in cohort(TRAIN, models, pools):
        y = outcomes(data, site, tick, req)
        for h in HORIZONS:
            rows[h].append((pool.view(h), y[h]))
    return {
        "version": VERSION,
        "scope": "synthetic_development",
        "sources": code(),
        "bundle": models.key,
        "experts": list(EXPERTS),
        "train_sites": list(TRAIN),
        "training_inputs": hashes(data, pools, TRAIN),
        "trained_at": stamp(max(map(available_at, TRAIN))),
        "gates": {
            h: {
                name: gate.fit(rows[h], adaptive=name == "adaptive")
                for name in ("fixed", "adaptive")
            }
            for h in HORIZONS
        },
    }


def calibrate(data: Path, pools: Path, models: Models, frozen: Row) -> Row:
    if (
        frozen["train_sites"] != list(TRAIN)
        or frozen["bundle"] != models.key
        or frozen["sources"] != code()
        or frozen["training_inputs"] != hashes(data, pools, TRAIN)
        or frozen["trained_at"] != stamp(max(map(available_at, TRAIN)))
    ):
        raise ValueError("Stale training artifact")
    records: dict[str, dict[str, list[tuple[int, int, Row, Array]]]] = {
        h: {a: [] for a in gate.ARMS} for h in HORIZONS
    }
    for site, tick, req, pool in cohort(CAL, models, pools):
        if req.origin.at < datetime.fromisoformat(frozen["trained_at"]):
            raise ValueError("Training results unavailable")
        forecasts = {}
        for h in HORIZONS:
            view = pool.view(h)
            weights = gate.policies(frozen["gates"][h], view, cold=pool.info["cold_start"])
            forecasts[h] = {a: view.predict(w) for a, w in weights.items()}
        y = outcomes(data, site, tick, req)
        for h in HORIZONS:
            for a in gate.ARMS:
                records[h][a].append((site, tick, forecasts[h][a], y[h]))
    return {
        **frozen,
        "cal_sites": list(CAL),
        "calibration_inputs": hashes(data, pools, CAL),
        "available_at": stamp(max(map(available_at, CAL))),
        "calibration": {h: {a: risk.fit(records[h][a]) for a in gate.ARMS} for h in HORIZONS},
    }


def issue_all(pools: Path, models: Models, selector: Row) -> Row:
    if selector["cal_sites"] != list(CAL) or selector["train_sites"] != list(TRAIN):
        raise ValueError("Wrong fit or calibration partition")
    rows = []
    for sites in (TEST, STRESS):
        for site, tick, req, pool in cohort(sites, models, pools):
            validate_snapshot(req, selector)
            rows.append(
                {
                    "site": site,
                    "tick": tick,
                    "cohort": split(site),
                    "snapshot": pool.info,
                    "horizons": {h: decide(pool, selector, h) for h in HORIZONS},
                }
            )
    return {"scope": "synthetic_development", "selector_sha256": sha(dump(selector)), "rows": rows}


def evaluate(data: Path, issued: Row) -> Row:
    # All test and stress rankings, risks and abstentions have been sealed.
    from scripts.selection_data import observed, probe

    for row in issued["rows"]:
        s, t = row["site"], row["tick"]
        if s not in (*TEST, *STRESS) or t not in TICKS or row["cohort"] != split(s):
            raise ValueError("Unexpected evaluation origin")
        req = probe(s, t, observed(s, 0)[:t])
        if sha(req.model_dump_json().encode()) != row["snapshot"]["request_sha256"]:
            raise ValueError("Mismatched decision request")
        y = outcomes(data, s, t, req)
        row["mechanism"] = describe(s)
        for h in HORIZONS:
            block = row["horizons"][h]
            block["control"] = controls_summary(y[h])
            for arm in block["arms"].values():
                arm["metrics"] = score(arm, y[h])
    return issued


def run(data: Path, pools: Path, models: Models, out: Path, stage: str) -> None:
    check_design()
    manifest(models, pools)
    out.mkdir(parents=True, exist_ok=True)
    train_path = out / "training.json"
    selected = out / "selector.json"
    issued = out / "issued.json"
    if stage in ("train", "all"):
        freeze(train_path, train(data, pools, models))
        print("Training frozen", flush=True)
    if stage in ("calibrate", "all"):
        freeze(selected, calibrate(data, pools, models, read(train_path)))
        print("Calibration frozen", flush=True)
    if stage in ("evaluate", "all"):
        selector = load_selector(selected, models)
        if selector["calibration_inputs"] != hashes(data, pools, CAL):
            raise ValueError("Different calibration inputs")
        freeze(issued, issue_all(pools, models, selector))
        print("All rankings and abstentions frozen", flush=True)
        scored = evaluate(data, read(issued))
        scored.update(
            G1="not_frozen",
            G2="NO_GO",
            issued_sha256=sha(issued.read_bytes()),
            evaluation_inputs={**hashes(data, pools, TEST), **hashes(data, pools, STRESS)},
            evaluation_sources={
                p.name: sha(p.read_bytes())
                for p in (Path(__file__), Path(__file__).with_name("selection_scores.py"))
            },
        )
        freeze(out / "scores.json", scored)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "data", "pools", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--stage", choices=("train", "calibrate", "evaluate", "all"), default="all")
    args = parser.parse_args()
    torch.set_num_threads(1)
    run(args.data, args.pools, Models.open(args.models), args.output, args.stage)
