"""Secondary sign-change experiment, isolated from the sealed review policy.

Only directional_score uses the two fitted admission models. privileged_score
has access to the generator and the true onset, and is evaluator-only.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, available_staff, initial_state
from scripts import shift14_data as data
from scripts import shift14_monitor as monitor
from scripts.adaptive_replay import freeze, read
from scripts.intrashift_stream import Stream
from scripts.latent_bed_turnover_data import CleaningMeter, redate
from scripts.latent_flow_benchmark import make_requests, meter
from scripts.latent_regime import Models
from scripts.latent_regime_data import PeerPressure, incoming
from scripts.latent_residual_fit import batch, nll, prediction
from scripts.latent_resource_training_data import calendar
from scripts.selection_data import build
from scripts.selection_snapshots import sha

Row = dict[str, Any]
NEW = range(14300, 14348)
METHODS = ("original", "directional", "privileged")
START = datetime(2027, 1, 11, 8, tzinfo=UTC)


@torch.no_grad()
def directional_score(models: Models, req: ScenarioRequest, prefix: Array) -> float:
    """Scan only the supplied contiguous factual prefix, without reading the scenario label."""
    if len(prefix) == 0:
        return 0.0
    b = batch(
        req,
        prefix[None, None],
        models.bundle.base,
        models.bundle.weights,
        factual_plan="no_op",
        prefix=True,
    )
    normal = []
    reversed_sign = []
    for name in ("linear", "graph-510"):
        delta = prediction(models.bundle.nets[name], b)

        def suffix(cost: torch.Tensor) -> Array:
            return np.asarray(-cost.double().sum(-1).flatten().flip(0).cumsum(0).numpy())

        normal.append(suffix(nll(b, delta)))
        reversed_sign.append(suffix(nll(b, -delta)))
    advantage = np.logaddexp(*reversed_sign) - np.logaddexp(*normal)
    if not np.isfinite(advantage).all():
        raise ValueError("Invalid sign comparison")
    return max(0.0, float(advantage.max()))


def privileged_score(req: ScenarioRequest, prefix: Array, amplitude: float) -> float:
    """Generator-informed binomial log likelihood ratio with known onset, never used for review."""
    beds = np.asarray([u.beds for u in req.origin.wards])
    staff = available_staff(req, ())
    prev = initial_state(req)
    pressure = PeerPressure(incoming(req))
    score = 0.0
    for i, row in enumerate(prefix):
        arrivals, admitted, exits, blocked = row[:, 3:7].T
        offset = amplitude * pressure(beds, staff[i], blocked, arrivals, exits)
        trials = np.minimum(prev[:, 0] + arrivals, beds - prev[:, 1] + exits - blocked)
        base = -1.3 + 1.7 * (staff[i] * 4 / beds) - 0.75 * np.tanh(prev[:, 2] / (10 * beds))
        if i >= data.CHANGE:
            score += float(
                (
                    trials * (np.logaddexp(0, base + offset) - np.logaddexp(0, base - offset))
                    - 2 * admitted * offset
                ).sum()
            )
        prev = row[:, :3]
    return score


@lru_cache(maxsize=2)
def extra_origins(site: int) -> tuple[ScenarioRequest, ...]:
    if site not in NEW:
        raise ValueError("Expected independent follow-up site")
    cases = [
        q for q in make_requests(site, 42, 1404, nodes=3) if len({v.unit_id for v in q.stays}) == 3
    ]
    result = []
    for i, base in enumerate(cases[: data.WARM + 1]):
        at = START + timedelta(days=i - data.WARM)
        raw = redate(base.model_dump(), at - base.origin.at)
        for stay in raw["stays"]:
            stay["id"] = f"D{i}-{stay['id']}"
        result.append(build(site, i, raw, None))
    return tuple(result)


def amplitude(site: int) -> float:
    if site in NEW:
        return float(np.random.default_rng([site, 1401]).uniform(0.75, 1.55))
    return float(data.describe(site, "stable")["before"])


def factual(site: int, day: int, condition: str) -> tuple[ScenarioRequest, Array]:
    if site not in NEW:
        return data.origin(site, day), data.observed(site, day, condition)
    i = day + data.WARM
    req = extra_origins(site)[i]
    seed = site * 10000 + i * 100
    pressure = PeerPressure(incoming(req))
    step = 48 * day
    a = amplitude(site)

    def offset(beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array) -> Array:
        nonlocal step
        sign = -1 if condition == "shift" and step >= data.CHANGE else 1
        step += 1
        return np.asarray(sign * a * pressure(beds, staff, blocked, arrivals, exits))

    path, _ = meter(
        req,
        (),
        seed,
        CleaningMeter(req, None, seed),
        realized_hours=calendar(req, site, i, 0).dispatch(None)[0],
        admission_offset=offset,
    )
    return req, path


def dates(site: int, day: int, i: int) -> tuple[datetime, datetime]:
    if site not in NEW:
        pair = data.receipt(site, day, i, "stable")
        if pair is None:
            raise ValueError("Expected ordinary reporting")
        return pair
    end = START + timedelta(days=day) + (i + 1) * data.HALF
    if day < 0:
        return end, end
    rng = np.random.default_rng([site, i, 1402])
    release = end + int(rng.choice([0, 0, 0, 1, 2])) * data.HALF
    return release, release + int(rng.random() < 0.25) * data.HALF


def scan(models: Models, site: int, condition: str) -> list[Row]:
    """Use the journal's as-of prefix to exclude every pending observation."""
    with closing(Stream(":memory:", models)) as stream:
        for day in range(-data.WARM, 0):
            past, x = factual(site, day, condition)
            stream.append_many(
                past, "no_op", [(i, r, *dates(site, day, i)) for i, r in enumerate(x)]
            )
        req, path = factual(site, 0, condition)
        rows = []
        for tick in data.TICKS:
            at = req.origin.at + tick * data.HALF
            received = [
                (i, r, *dates(site, 0, i))
                for i, r in enumerate(path[:tick])
                if dates(site, 0, i)[1] <= at
            ]
            stream.append_many(req, "no_op", received)
            usable = stream.intervals(req.origin.hospital_id, at)
            n = sum(e.start >= req.origin.at for e in usable)
            prefix = path[:n]
            sig = monitor._scan(usable, at)
            rows.append(
                {
                    "tick": tick,
                    "usable": n,
                    "prefix_sha256": sha(prefix.tobytes()),
                    "original": float(sig["score"] or 0.0),
                    "directional": directional_score(models, req, prefix),
                    "privileged": privileged_score(req, prefix, amplitude(site)),
                }
            )
        return rows


def panel(models: Models, sites: range, thresholds: Row) -> Row:
    rows: list[Row] = []
    for s in sites:
        pair = {c: scan(models, s, c) for c in ("stable", "shift")}
        if pair["stable"][0] != pair["shift"][0]:
            raise ValueError("Prechange information differs")
        rows.append({"site": s, **pair})
    return {
        "sites": len(sites),
        "rows": rows,
        "indistinguishable": {
            str(t): sum(
                v["stable"][i]["prefix_sha256"] == v["shift"][i]["prefix_sha256"] for v in rows
            )
            for i, t in enumerate(data.TICKS)
        },
        "alerts": {
            m: {
                c: sum(any(x[m] > thresholds[m] for x in v[c][1:]) for v in rows)
                for c in ("stable", "shift")
            }
            for m in METHODS
        },
    }


def run(models: Models, results: Path, out: Path) -> None:
    cal = read(results / "calibration.json")
    if cal["bundle"] != models.key or set(NEW) & set(data.SITES):
        raise ValueError("Wrong model or overlapping sites")
    baseline = [scan(models, s, "stable") for s in data.CAL]
    thresholds = {
        m: sorted(max(x[m] for x in row) for row in baseline)[monitor.RANK - 1] for m in METHODS
    }
    if thresholds["original"] != cal["monitor"]["threshold"]:
        raise ValueError("Changed primary detector")
    settings = {
        "scope": "exploratory_detection_only",
        "G2": "NO_GO",
        "bundle": models.key,
        "source_sha256": sha(Path(__file__).read_bytes()),
        "thresholds": thresholds,
    }
    out.mkdir(parents=True, exist_ok=True)
    freeze(out / "thresholds.json", settings)
    # No estimates from the original evaluation panel are used to fit the new statistic.
    for name, sites in (("original", data.TEST), ("independent", NEW)):
        freeze(out / (name + ".json"), {**settings, **panel(models, sites, thresholds)})
        print(name, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "results", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    run(Models.open(args.models), args.results, args.output)
