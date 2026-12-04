"""Calibrate on stable sites, seal all comparisons, then evaluate against paired futures."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts import selection_risk as risk
from scripts import shift14_data as data
from scripts import shift14_monitor as monitor
from scripts.adaptive_replay import freeze, read
from scripts.intrashift_stream import Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.selection_pool import digest
from scripts.selection_snapshots import sha
from scripts.shift14_cache import HORIZONS, Arrays, controls, key, predictions, request
from scripts.shift14_decision import (
    GROUPS,
    VERSION,
    code,
    compare,
    forecast,
    observe,
    subset,
    validate,
    weights,
)
from scripts.shift14_plans import actions

Row = dict[str, Any]
SCOPE = "synthetic_development"
PROTOCOL = "8476303405d83375dcee19f9501f5e8c651c418e47b51b3cef6faa7f718ed683"


def design() -> None:
    if (
        set(data.CAL) & set(data.TEST)
        or len(data.CAL) != 24
        or len(data.TEST) != 24
        or tuple(data.TICKS) != monitor.TICKS
        or data.TICKS != risk.TICKS
        or max(map(data.available_at, data.CAL))
        >= min(data.origin(s, -data.WARM).origin.at for s in data.TEST)
    ):
        raise ValueError("Need disjoint, chronological cohorts and fixed looks")


def snapshots(
    site: int, condition: str, models: Models, cache: Path
) -> Iterator[tuple[int, ScenarioRequest, Row, Row, Arrays]]:
    with closing(Stream(":memory:", models)) as stream:
        previous = None
        for t in data.TICKS:
            req = request(site, t, condition)
            for day in range(-data.WARM, 1):
                obs = data.delivered(site, day, req.origin.at, condition, previous)
                if obs is not None:
                    stream.append_many(
                        data.origin(site, day),
                        obs.executed,
                        [
                            (i.index, np.asarray(i.row), i.released, i.recorded)
                            for i in obs.intervals
                        ],
                    )
            previous = req.origin.at
            info, signal = observe(stream, req)
            arrays = predictions(cache, req, models)
            yield t, req, info, signal, arrays


def fit(models: Models, cache: Path) -> Row:
    scans = []
    inputs = {}
    samples: dict[str, dict[str, list[tuple[int, int, Row, Array]]]] = {
        h: {g: [] for g in GROUPS} for h in HORIZONS
    }
    for s in data.CAL:
        for t, req, info, signal, arrays in snapshots(s, "stable", models, cache):
            scans.append((s, t, signal))
            parts = actions(req)
            y = controls(cache, s, t, "stable", req)
            inputs[f"{s}-{t}"] = {"forecast": digest(info, arrays), "control": digest({}, y)}
            for h in HORIZONS:
                f = forecast(req, arrays[h], weights(info, h))
                for group in GROUPS:
                    ids, sub = subset(f, parts, group)
                    samples[h][group].append((s, t, sub, y[h][:, ids]))
    return {
        "version": VERSION,
        "scope": SCOPE,
        "G2": "NO_GO",
        "protocol_sha256": PROTOCOL,
        "bundle": models.key,
        "sources": code(),
        "available_at": stamp(max(map(data.available_at, data.CAL))),
        "inputs": inputs,
        "monitor": monitor.fit(scans),
        "risk": {h: {g: risk.fit(samples[h][g]) for g in GROUPS} for h in HORIZONS},
    }


def site_rows(site: int, models: Models, cache: Path, cal: Row) -> list[Row]:
    rows = []
    first = None
    for condition in data.CONDITIONS:
        for tick, req, info, signal, arrays in snapshots(site, condition, models, cache):
            validate(cal, models, req)
            result = compare(req, info, signal, arrays, cal)
            if tick == data.CHANGE:
                if first is not None and dump(result) != first:
                    raise ValueError("Condition leaked before any observable divergence")
                first = dump(result)
            rows.append(
                {
                    "site": site,
                    "tick": tick,
                    "condition": condition,
                    "forecast_sha256": digest(info, arrays),
                    **result,
                }
            )
    return rows


def seal(models: Models, cache: Path, cal: Row) -> Row:
    if cal["monitor"]["sites"] != list(data.CAL) or cal["protocol_sha256"] != PROTOCOL:
        raise ValueError("Wrong calibration panel or protocol")
    rows = []
    for s in data.TEST:
        rows.extend(site_rows(s, models, cache, cal))
        print("Forecasts", s, flush=True)
    return {"scope": SCOPE, "G2": "NO_GO", "calibration_sha256": sha(dump(cal)), "rows": rows}


def verify(issued: Row, cal: Row, models: Models) -> None:
    if (
        issued["calibration_sha256"] != sha(dump(cal))
        or cal["sources"] != code()
        or cal["bundle"] != models.key
        or [(r["site"], r["condition"], r["tick"]) for r in issued["rows"]]
        != [(s, c, t) for s in data.TEST for c in data.CONDITIONS for t in data.TICKS]
    ):
        raise ValueError("Changed or incomplete sealed comparison")


def diagnostic(rows: list[Row], h: str) -> Row:
    out: Row = dict.fromkeys(
        (
            "possible",
            "eligible",
            "after_hold",
            "confirmed",
            "confirmed_after_hold",
            "aliases",
            "joint_options",
            "common_kept",
            "common_combos",
            "common_changed",
        ),
        0,
    )
    common_gain = []
    common_loss = []
    common_success = []
    for row in rows:
        b = row["horizons"][h]
        q = b["compensation"]
        names = b["forecast"]["plans"]
        y = b["control"]
        means = np.asarray(y["by_unit"])
        cost = means.sum(1)
        harm = (means - means[0]).max(1).clip(min=0)
        out["aliases"] += len(b["aliases"])
        out["joint_options"] += sum(len(v) > 1 for v in row["actions"].values())
        out["possible"] += bool(q["candidates"])
        i = names.index(b["common_screen"])
        common_gain.append(float(cost[0] - cost[i]))
        out["common_changed"] += int(b["common_screen"] != b["screen"]["combined"])
        if i:
            out["common_kept"] += 1
            out["common_combos"] += len(row["actions"][names[i]]) > 1
            common_loss.append(y["p_loss60"][i])
            common_success.append(y["p_success"][i])
        if q["alternative"] is None:
            continue
        j = names.index(q["alternative"])
        passed = bool(cost[j] < cost[0] and harm[j] < harm[names.index(q["reference"])])
        visible = not row["monitor"]["withhold"]
        out["eligible"] += 1
        out["confirmed"] += passed
        out["after_hold"] += visible
        out["confirmed_after_hold"] += passed and visible
    return {
        **out,
        "n": len(rows),
        "common_gain": float(np.mean(common_gain)),
        "common_loss60": float(np.mean(common_loss)) if common_loss else None,
        "common_success": float(np.mean(common_success)) if common_success else None,
    }


def report(rows: list[Row]) -> Row:
    from scripts.shift14_scores import summarize

    return {
        **summarize(rows),
        "compensation": {
            c: {h: diagnostic([r for r in rows if r["condition"] == c], h) for h in HORIZONS}
            for c in data.CONDITIONS
        },
    }


def evaluate(models: Models, cache: Path, out: Path, *, fresh: bool) -> None:
    from scripts.shift14_scores import evaluate_row

    path = out / "issued.json"
    issued = read(path)
    verify(issued, read(out / "calibration.json"), models)
    results = []
    hashes = {}
    paths = 0
    for row in issued["rows"]:
        s, c, t = row["site"], row["condition"], row["tick"]
        req = request(s, t, c)
        if key(req) != row["snapshot"]["request_sha256"] or actions(req) != row["actions"]:
            raise ValueError("Decision or menu changed before evaluation")
        y = controls(cache, s, t, c, req, fresh=fresh, create=True)
        regime = "shift" if c in ("shift", "both") else "stable"
        name = f"{s}-{t}-{regime}"
        checksum = digest({}, y)
        if name not in hashes:
            hashes[name] = checksum
            paths += int(np.prod(y["H8"].shape[:2]))
        elif hashes[name] != checksum:
            raise ValueError("Delayed labels changed physical outcomes")
        results.append(evaluate_row(row, y))
        if c == "both" and t == data.TICKS[-1]:
            print("New draws" if fresh else "Primary controls", s, flush=True)
    common = {
        "issued_sha256": sha(path.read_bytes()),
        "G2": "NO_GO",
        "G1": "not_frozen",
        "control_hashes": hashes,
        "unique_control_paths": paths,
        "scoring_sources": {
            p: sha(Path(__file__).with_name(p + ".py").read_bytes())
            for p in ("shift14_scores", "selection_scores", "summarize_selection")
        },
    }
    if fresh:
        freeze(
            out / "sensitivity.json",
            {
                **common,
                "scope": "post_hoc_synthetic_development",
                "draws": [33, 96],
                "results": report(results),
            },
        )
    else:
        freeze(out / "scores.json", {**common, "scope": SCOPE, "draws": [1, 32], "rows": results})
        freeze(
            out / "summary.json",
            {
                "scope": SCOPE,
                "G2": "NO_GO",
                "scores_sha256": sha((out / "scores.json").read_bytes()),
                "results": report(results),
            },
        )


def run(models: Models, cache: Path, out: Path, stage: str) -> None:
    design()
    out.mkdir(parents=True, exist_ok=True)
    cal = out / "calibration.json"
    if stage in ("all", "fit"):
        freeze(cal, fit(models, cache))
        print("Frozen calibration", flush=True)
    if stage in ("all", "seal"):
        freeze(out / "issued.json", seal(models, cache, read(cal)))
        print("All forecasts, holds and reviews sealed", flush=True)
    if stage in ("all", "evaluate"):
        evaluate(models, cache, out, fresh=False)
    if stage in ("all", "sensitivity"):
        evaluate(models, cache, out, fresh=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "cache", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument(
        "--stage", choices=("all", "fit", "seal", "evaluate", "sensitivity"), default="all"
    )
    args = p.parse_args()
    torch.set_num_threads(1)
    run(Models.open(args.models), args.cache, args.output, args.stage)
