"""Audit the additional hold without modifying the primary experiment or its decisions."""

from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
import torch

from scripts import shift14_data as data
from scripts.adaptive_replay import freeze, read
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import replay
from scripts.selection_snapshots import sha
from scripts.shift14_cache import HORIZONS, controls, request
from scripts.shift14_watch import watch

Row = dict[str, Any]


def combined(panel: Row) -> Row:
    thresholds = panel["thresholds"]
    return {
        c: sum(
            any(v[k] > thresholds[k] for v in site[c][1:] for k in ("original", "directional"))
            for site in panel["rows"]
        )
        for c in ("stable", "shift")
    }


def classification(counts: list[int]) -> Row:
    tn, fp, fn, tp = counts
    return {
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "tp": tp,
        "sensitivity": tp / (tp + fn) if tp + fn else None,
        "specificity": tn / (tn + fp) if tn + fp else None,
    }


def reliability(panel: Row, rows: list[Row], cache: Path, fresh: bool) -> Row:
    lookup = {
        (r["site"], c, v["tick"]): v
        for r in panel["rows"]
        for c in ("stable", "shift")
        for v in r[c]
    }
    counts = {h: [0, 0, 0, 0] for h in HORIZONS}
    for row in rows:
        s, c, t = row["site"], row["condition"], row["tick"]
        if c not in ("stable", "shift") or t == data.CHANGE:
            continue
        v = lookup[s, c, t]
        if v["original"] != (row["monitor"]["score"] or 0.0):
            raise ValueError("Primary score changed")
        hold = row["monitor"]["withhold"] or v["directional"] > panel["thresholds"]["directional"]
        y = controls(cache, s, t, c, request(s, t, c), fresh=fresh)
        for h in HORIZONS:
            b = row["horizons"][h]
            f = b["forecast"]
            singles = [i for i, n in enumerate(f["plans"]) if len(row["actions"][n]) == 1]
            total = y[h][:, 0].sum(1)
            coverage = np.mean((total >= f["total_p10"][0]) & (total <= f["total_p90"][0]))
            p = ((y[h][:, singles] - y[h][:, :1]).max(2) > 60).mean(0)
            error = np.mean(abs(p - np.asarray(b["calibrated"]["p_loss60"])[singles]))
            bad = coverage < 0.60 or error >= 0.15 - 1e-12
            counts[h][2 * int(bad) + int(hold)] += 1
    return {h: classification(v) for h, v in counts.items()}


def example(models: Models, results: Path, folder: Path, expected: Row) -> None:
    # Illustrative case selected after the main experiment to exercise the extra hold.
    site, tick, condition = data.TEST[0], 15, "shift"
    req = request(site, tick, condition)
    out = folder / "example"
    out.mkdir(exist_ok=True)
    (out / "decision.json").write_text(req.model_dump_json())
    with TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "journal.db"
        for i, day in enumerate(range(-data.WARM, 1)):
            origin = data.origin(site, day)
            obs = data.delivered(site, day, req.origin.at, condition)
            if obs is None:
                raise ValueError("Missing example observations")
            (out / f"shift-{i}.json").write_text(origin.model_dump_json())
            (out / f"received-{i}.json").write_text(obs.model_dump_json())
            replay(models, ledger, origin, obs)
        result = watch(
            models,
            ledger,
            data.origin(site, 0),
            req,
            results / "calibration.json",
            folder / "thresholds.json",
        )
        alert = result["monitor"]["directional"]
        if (
            alert["score"] != expected["directional"]
            or not alert["alarm"]
            or any(
                b["review"] != "no_op" or b["probabilities"] is not None
                for b in result["horizons"].values()
            )
        ):
            raise ValueError("Directional replay failed to suspend")
        (out / "expected.json").write_bytes(dump(result))


def run(models: Models, results: Path, cache: Path, folder: Path) -> None:
    a, b = [read(folder / (k + ".json")) for k in ("original", "independent")]
    issued = read(results / "issued.json")
    for panel in (a, b):
        for key, value in read(folder / "thresholds.json").items():
            if panel[key] != value:
                raise ValueError("Unmatched directional panel")
    freeze(
        folder / "additional_hold.json",
        {
            "scope": "exploratory_detection_only",
            "G2": "NO_GO",
            "issued_sha256": sha((results / "issued.json").read_bytes()),
            "original_sites_either_drift": combined(a),
            "new_sites_either_drift": combined(b),
            "original_reliability": reliability(a, issued["rows"], cache, False),
            "fresh_draws_reliability": reliability(a, issued["rows"], cache, True),
        },
    )
    example(models, results, folder, a["rows"][0]["shift"][-1])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "results", "cache", "direction"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    run(Models.open(args.models), args.results, args.cache, args.direction)
