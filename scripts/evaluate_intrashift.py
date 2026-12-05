"""Paired factorial evaluation of receipt timing and model averaging, development only."""

from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import (
    ACTIVE_THRESHOLD,
    DAILY_RESET,
    PRIOR,
    SCALES,
    estimate,
    rolling,
    stamp,
)
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts.evaluate_latent_residual import rank
from scripts.evaluate_latent_resource_graph import short
from scripts.intrashift_data import (
    DRAWS,
    PANELS,
    SITES,
    SWITCH,
    TICKS,
    WARM,
    active,
    controls,
    observed,
    origin,
    probe,
)
from scripts.intrashift_mixture import Mixture
from scripts.intrashift_stream import Stream
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import plans
from scripts.regime_replay import flags
from scripts.replay_intrashift import point, weights

Row = dict[str, Any]
CLOCKS = ("delayed", "prompt")
HORIZONS = ("H4", "H8")
FILTERS = ("batch", "interval", "shift", "linear")
ARMS = ("physical", "frozen", *(f + "_" + mode for f in FILTERS for mode in ("point", "mix")))
STEP = timedelta(minutes=30)
VERSION = "intrashift-v1"
PRIMARY = "interval_mix"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def receipt(start: datetime, site: int, index: int, clock: str) -> tuple[datetime, datetime]:
    """Same clocks for both mechanisms. Publication and ingestion are distinct."""
    if clock not in CLOCKS or index not in range(16):
        raise ValueError("Unknown clock or interval")
    end = start + (index + 1) * STEP
    if clock == "prompt":
        return end, end
    released = end + (0, 2, 0, 1, 0, 0, 1)[(site + index) % 7] * STEP
    recorded = released + int((site + index) % 4 == 0) * STEP
    outage = start + (3 + site % 9) * STEP
    if outage <= recorded < outage + 3 * STEP:
        recorded = outage + 3 * STEP
    return released, recorded


def history(site: int, panel: str, clock: str, models: Models) -> list[Row]:
    """Walk actual receipts in order. Do not even submit future records to the filter."""
    current = origin(site, 0)
    hospital = current.origin.hospital_id
    start = current.origin.at
    with closing(Stream(":memory:", models)) as stream:
        for day in range(-WARM, 0):
            req = origin(site, day)
            rows = observed(site, day, panel)
            stream.append_many(
                req,
                "no_op",
                [(j, y, *receipt(req.origin.at, site, j, "prompt")) for j, y in enumerate(rows)],
            )
        completed = stream.completed(hospital, start)
        if len(completed) != WARM:
            raise ValueError("Incomplete warm-up")
        frozen = rolling(completed, "graph")
        fact = observed(site, 0, panel)
        schedule = [receipt(start, site, j, clock) for j in range(len(fact))]
        states = []
        for k in range(17):
            now = start + k * STEP
            new = sorted((t, j, r) for j, (r, t) in enumerate(schedule) if t == now)
            if new:
                stream.append_many(current, "no_op", [(j, fact[j], r, t) for t, j, r in new])
            intervals = stream.intervals(hospital, now)
            whole = stream.completed(hospital, now)
            # Identical within-shift scoring and ageing for the factorial controls.
            # Only availability changes. The original shift filter is separate.
            held = [
                e for e in intervals if any(w.start <= e.start and e.end <= w.end for w in whole)
            ]
            filters = {
                "interval": stream.as_of(hospital, now, "graph", "interval"),
                "linear": stream.as_of(hospital, now, "linear", "interval"),
                "shift": stream.as_of(hospital, now, "graph", "shift"),
                "batch": estimate(held, "graph", now),
            }
            arms = {"physical": point(0), "frozen": point(frozen)}
            for name, state in filters.items():
                arms[name + "_point"] = weights(state, mix=False)
                arms[name + "_mix"] = weights(state, mix=True)
            used = sum(e.start >= start for e in intervals)
            states.append(
                {
                    "tick": k,
                    "at": stamp(now),
                    "new": [j for _, j, _ in new],
                    "used": used,
                    "pending": sum(t <= now for _, t in schedule) - used,
                    "post_change_used": max(0, used - SWITCH),
                    "states": {name: asdict(state) for name, state in filters.items()},
                    "weights": arms,
                }
            )
    return states


def score(req: ScenarioRequest, forecast: Row, actual: Array) -> Row:
    """Score frozen forecasts against independent, plan-paired futures."""
    names = [p.name for p in plans(req)]
    if forecast["plans"] != names or forecast["unit_ids"] != [w.id for w in req.origin.wards]:
        raise ValueError("Control and forecast must use the same ordered plans and wards")
    row = rank(req, names, np.asarray(forecast["predicted_by_unit"]), actual, forecast["flagged"])
    for key in ("choice", "restricted_choice"):
        if row[key] != forecast[key]:
            raise ValueError("Inconsistent ranking")
    costs = actual.sum(axis=2)
    worse = (actual - actual[:, :1]) > 0
    p = np.asarray(forecast["probability_worse"])
    low, high = (np.asarray(forecast[k]) for k in ("total_p10", "total_p90"))
    metrics: Row = row["metrics"]
    metrics.update(
        brier_worse=float(np.mean((p[None, 1:] - worse[:, 1:]) ** 2)),
        coverage80=float(np.mean((costs >= low) & (costs <= high))),
        width80=float(np.mean(high - low)),
        interval_score80=float(
            np.mean(high - low + 10 * (np.maximum(low - costs, 0) + np.maximum(costs - high, 0)))
        ),
        unstable_best=float(len(set(row["control_best_by_half"])) > 1),
        restricted_maintenance=float(row["restricted_choice"] == "no_op"),
        forecast_review=float(forecast["flagged"][names.index(row["choice"])]),
    )
    return metrics


def evaluate_probe(
    req: ScenarioRequest,
    states: dict[str, Row],
    models: Models,
    data: Path,
    site: int,
    panel: str,
    tick: int,
) -> Row:
    engine = Mixture(req, models)
    predictions: dict[str, dict[str, Row]] = {}
    references: dict[str, dict[str, str]] = {}
    for clock, state in states.items():
        if state["at"] != stamp(req.origin.at) or set(state["weights"]) != set(ARMS):
            raise ValueError("Mismatched decision date or arms")
        references[clock] = {}
        for arm, w in state["weights"].items():
            model = "linear" if arm.startswith("linear_") else "graph"
            key = sha(dump([model, w]))[:20]
            if key not in predictions:
                predictions[key] = {h: engine.compact(w, model, h) for h in HORIZONS}
            references[clock][arm] = key
    # No control path is opened until both clocks and all forecasts are fixed.
    paths = controls(data, site, panel, tick, req)
    menu = plans(req)
    if paths.shape != (DRAWS, len(menu), 16, len(req.origin.wards), 8):
        raise ValueError("Unexpected control shape")
    for path in paths.transpose(1, 2, 0, 3, 4):
        check_conservation(req, path)
    truth = {}
    for h, snapshot in (("H4", short(req)), ("H8", req)):
        waits = np.stack(
            [wait_by_unit(snapshot, p[: snapshot.steps]) for p in paths.transpose(1, 2, 0, 3, 4)],
            axis=1,
        )
        costs = waits.sum(2)
        ties = costs == costs.min(1, keepdims=True)
        truth[h] = {
            "by_unit": waits.mean(0).tolist(),
            "probability_worse": ((waits - waits[:, :1]) > 0).mean(0).tolist(),
            "probability_best": (ties / ties.sum(1, keepdims=True)).mean(0).tolist(),
            "flagged": flags(snapshot, waits),
        }
        for pair in predictions.values():
            pair[h]["metrics"] = score(snapshot, pair[h], waits)
    return {
        "tick": tick,
        "request_sha256": sha(req.model_dump_json().encode()),
        "controls_sha256": sha(np.asarray(paths, dtype="<f8").tobytes()),
        "active": active(panel, tick),
        "references": references,
        "predictions": predictions,
        "truth": truth,
    }


def site_result(site: int, models: Models, data: Path) -> Row:
    result = {}
    for panel in PANELS:
        streams = {c: history(site, panel, c, models) for c in CLOCKS}
        path = observed(site, 0, panel)
        probes = []
        for tick in TICKS:
            req = probe(site, tick, path[:tick].copy())
            probes.append(
                evaluate_probe(
                    req, {c: streams[c][tick] for c in CLOCKS}, models, data, site, panel, tick
                )
            )
        result[panel] = {"streams": streams, "probes": probes}
    return result


def sources() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts"
    names = (
        "evaluate_intrashift",
        "intrashift_data",
        "intrashift_mixture",
        "intrashift_stream",
        "replay_intrashift",
        "regime_replay",
    )
    files = [script / (n + ".py") for n in names] + list(script.glob("*latent*.py"))
    files.extend((root / "src/hospitalos/latent_world").glob("*.py"))
    return {str(p.relative_to(root)): sha(p.read_bytes()) for p in sorted(files)}


def protocol(models: Models) -> Row:
    return {
        "method": VERSION,
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "sites": list(SITES),
        "panels": list(PANELS),
        "ticks": list(TICKS),
        "warm": WARM,
        "switch": SWITCH,
        "draws": DRAWS,
        "clocks": CLOCKS,
        "arms": ARMS,
        "primary": PRIMARY,
        "scales": SCALES,
        "prior": PRIOR,
        "daily_reset": DAILY_RESET,
        "threshold": ACTIVE_THRESHOLD,
        "bundle": models.key,
        "sources": sources(),
    }


def inputs(data: Path, site: int) -> dict[str, str]:
    files = sorted(data.glob(f"{site}-*.npz"))
    if len(files) != len(PANELS) * len(TICKS):
        raise ValueError(f"Incomplete control corpus for site {site}")
    return {f.name: sha(f.read_bytes()) for f in files}


def evaluate(data: Path, folder: Path, output: Path, sites: list[int]) -> None:
    if not sites or not set(sites) <= set(SITES):
        raise ValueError("Unknown sites")
    models = Models.open(folder)
    output.mkdir(parents=True, exist_ok=True)
    manifest = output / "protocol.json"
    spec = protocol(models)
    if not manifest.exists():
        manifest.write_bytes(dump(spec))
    if manifest.read_bytes() != dump(spec):
        raise ValueError("Incompatible sources or protocol. Use a fresh results directory")
    for site in sites:
        target = output / f"{site}.json"
        hashes = inputs(data, site)
        key = sha(dump([spec, hashes]))
        if target.exists():
            row = json.loads(target.read_bytes())
            if row["key"] != key or sha(dump(row["panels"])) != row["sha256"]:
                raise ValueError("Invalid or stale result")
        else:
            panels = site_result(site, models, data)
            if sources() != spec["sources"] or inputs(data, site) != hashes:
                raise ValueError("Changed sources or data during evaluation")
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(
                dump(
                    {
                        "site": site,
                        "inputs": hashes,
                        "key": key,
                        "panels": panels,
                        "sha256": sha(dump(panels)),
                    }
                )
            )
            tmp.replace(target)
        print("Verified", site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "data", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sites", type=int, nargs="+", default=list(SITES))
    args = parser.parse_args()
    torch.set_num_threads(1)
    evaluate(args.data, args.models, args.output, args.sites)
