"""Prequential evaluation on paired three-ward histories. Development only."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import (
    ACTIVE_THRESHOLD,
    DAILY_RESET,
    PRIOR,
    SCALES,
    VERSION,
    Evidence,
    Ledger,
    rolling,
    stamp,
)
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.latent_regime_data import DRAWS, SITES, STEPS, WARM, WORLDS, factual, read, request
from scripts.latent_residual_fit import Policy
from scripts.regime_replay import Replay

PANELS = ("off_on_off", "on_off_on", "always_off", "always_on")
CLOCKS = ("delayed", "prompt")
ARMS = ("physical", "frozen", "rolling6", "rolling2", "linear", "adaptive")
BLOCK = STEPS // 3
HORIZONS = ("H4", "H8")
PRIMARY = "adaptive"


def world(panel: str, day: int) -> str:
    if panel not in PANELS or not -WARM <= day < STEPS:
        raise ValueError("Unknown regime sequence or day")
    active = panel in ("on_off_on", "always_on")
    if panel in PANELS[:2] and BLOCK <= day < 2 * BLOCK:
        active = not active
    return WORLDS[int(active)]


@lru_cache(maxsize=256)
def receipt(site: int, day: int, clock: str) -> tuple[datetime, datetime]:
    if clock not in CLOCKS:
        raise ValueError("Invalid arrival clock")
    end = request(site, day + WARM).origin.at + timedelta(hours=8)
    if day < 0 or clock == "prompt":
        return end, end
    # Same publication and ingestion schedule across regimes. Out-of-order
    # results and a five-day reporting interruption staggered by site.
    release = end + timedelta(hours=(0, 48, 24, 72, 0, 96, 24, 0, 48)[(day + site) % 9])
    start = request(site, WARM + 4 + site % 12).origin.at
    stop = start + timedelta(days=5)
    arrived = release + timedelta(hours=(0, 3, 18)[(site + day) % 3])
    return release, stop if start <= arrived < stop else arrived


@dataclass
class Stream:
    panel: str
    clock: str
    ledger: Ledger = field(default_factory=lambda: Ledger(":memory:"))
    received: set[int] = field(default_factory=set)
    frozen: float | None = None

    def update(
        self,
        data: Path,
        models: Models,
        site: int,
        day: int,
        cache: dict[tuple[int, str], Evidence],
    ) -> list[int]:
        now = request(site, WARM + day).origin.at
        arrivals = []
        for j in range(-WARM, day):
            if j in self.received:
                continue
            released, recorded = receipt(site, j, self.clock)
            if recorded <= now:
                arrivals.append((recorded, j, released))
        for recorded, j, released in sorted(arrivals):
            mechanism = world(self.panel, j)
            key = (j, mechanism)
            if key not in cache:
                path = factual(data, site, WARM + j, mechanism)
                cache[key] = models.evidence(
                    request(site, WARM + j),
                    path[0, 0],
                    executed="no_op",
                    released=released,
                    recorded=recorded,
                )
            self.ledger.append(replace(cache[key], released=released, recorded=recorded))
            self.received.add(j)
        return [j for _, j, _ in sorted(arrivals)]

    def policies(
        self, models: Models, req: ScenarioRequest
    ) -> tuple[dict[str, Policy], dict[str, Any]]:
        rows = self.ledger.as_of(req.origin.hospital_id, models.key, req.origin.at)
        if self.frozen is None:
            if len(rows) != WARM:
                raise ValueError("Only the six warm-up shifts may initialize frozen adaptation")
            self.frozen = rolling(rows, "graph")
        graph = models.decide(self.ledger, req)
        linear = models.decide(self.ledger, req, "linear")
        arms = {
            "physical": models.physical(),
            "frozen": models.policy(req, "graph", self.frozen, "frozen"),
            "rolling6": models.policy(req, "graph", rolling(rows, "graph"), "rolling6"),
            "rolling2": models.policy(req, "graph", rolling(rows[-2:], "graph"), "rolling2"),
            "linear": linear.policy,
            "adaptive": graph.policy,
        }
        return arms, {"adaptive": asdict(graph.estimate), "linear": asdict(linear.estimate)}


def compromise(row: dict[str, Any]) -> None:
    # Illustrative equal cost for total wait and positive harm in the most
    # affected ward. It does not remove alerts or authorize an intervention.
    p = np.asarray(row["predicted_by_unit"])
    y = np.asarray(row["control_by_unit"])
    objective = p.sum(1) + np.maximum(0, (p - p[0]).max(1))
    j = min(range(len(p)), key=lambda i: (objective[i], (p[i] - p[0]).max(), i))
    row["balanced_choice"] = row["plans"][j]
    row["metrics"].update(
        {
            "balanced_regret": float(y[j].sum() - y.sum(1).min()),
            "balanced_worst_unit_change": float((y[j] - y[0]).max()),
            "balanced_control_requires_review": float(row["control_flagged"][j]),
        }
    )


def run_site(data: Path, models: Models, site: int, *, verify: bool = True) -> list[dict[str, Any]]:
    streams = [Stream(p, c) for p in PANELS for c in CLOCKS]
    evidence: dict[tuple[int, str], Evidence] = {}
    result = []
    verified: set[str] = set()
    try:
        for day in range(STEPS):
            req = request(site, WARM + day)
            runner = Replay(req, models.physical())
            forecasts = {}
            decisions: dict[str, dict[str, Any]] = {}
            for stream in streams:
                arrivals = stream.update(data, models, site, day, evidence)
                policies, estimates = stream.policies(models, req)
                decision: dict[str, Any] = {
                    "received_days": arrivals,
                    "estimates": estimates,
                    "arms": {},
                }
                decisions.setdefault(stream.clock, {})[stream.panel] = decision
                for name, policy in policies.items():
                    kind = "linear" if name == "linear" else "graph"
                    key = f"{kind}-{policy.scale}" if policy.scale else "physical"
                    if key not in forecasts:
                        forecasts[key] = runner.forecast(policy)
                    # Compare independent H4/H8 product replays once per
                    # site and active architecture as well as the baseline.
                    check = kind if policy.scale else "physical"
                    if verify and check not in verified:
                        runner.verify(policy)
                        verified.add(check)
                    decision["arms"][name] = {"scale": policy.scale, "forecast": key}
            # All predictions for this origin are fixed before opening the
            # independent evaluation futures. None of those paths enter adaptation.
            scores: dict[str, dict[str, Any]] = {}
            for mechanism in WORLDS:
                _, truth = read(data, site, WARM + day, mechanism)
                wanted = {
                    a["forecast"]
                    for c in CLOCKS
                    for p in PANELS
                    if world(p, day) == mechanism
                    for a in decisions[c][p]["arms"].values()
                }
                scores[mechanism] = {}
                for key in sorted(wanted):
                    row = runner.score(forecasts[key], truth)
                    for h in HORIZONS:
                        compromise(row[h])
                    scores[mechanism][key] = row
            result.append(
                {
                    "day": day,
                    "at": stamp(req.origin.at),
                    "decisions": decisions,
                    "scores": scores,
                    "verified_to_date": sorted(verified),
                }
            )
    finally:
        for stream in streams:
            stream.ledger.close()
    return result


def outcome(day: dict[str, Any], clock: str, panel: str, arm: str, horizon: str) -> dict[str, Any]:
    key = day["decisions"][clock][panel]["arms"][arm]["forecast"]
    result: dict[str, Any] = day["scores"][world(panel, day["day"])][key][horizon]
    return result


def sha(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def sources() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    paths = sorted(
        [
            *(root / "scripts").glob("*latent*.py"),
            root / "scripts/regime_replay.py",
            *(root / "src/hospitalos/latent_world").glob("*.py"),
        ]
    )
    return {str(p.relative_to(root)): sha(p) for p in paths}


def evaluate(data: Path, folder: Path, output: Path) -> None:
    models = Models.open(folder)
    output.mkdir(parents=True, exist_ok=True)
    protocol = {
        "method": VERSION,
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "sites": list(SITES),
        "steps": STEPS,
        "warm": WARM,
        "draws": DRAWS,
        "panels": PANELS,
        "clocks": CLOCKS,
        "primary_clock": "delayed",
        "primary": PRIMARY,
        "scales": SCALES,
        "prior": PRIOR,
        "daily_reset": DAILY_RESET,
        "active_threshold": ACTIVE_THRESHOLD,
        "bundle": models.key,
        "sources": sources(),
    }
    manifest = output / "protocol.json"
    if manifest.exists() and manifest.read_bytes() != dump(protocol):
        raise ValueError("Different protocol or source version. Use a fresh output directory")
    if not manifest.exists():
        manifest.write_bytes(dump(protocol))
    for site in SITES:
        inputs = {f"{site}-{i}.npz": sha(data / f"{site}-{i}.npz") for i in range(WARM + STEPS)}
        key = hashlib.sha256(dump([protocol, inputs])).hexdigest()
        dest = output / f"{site}.json"
        if dest.exists():
            item = json.loads(dest.read_bytes())
            if (
                item["key"] != key
                or hashlib.sha256(dump(item["days"])).hexdigest() != item["sha256"]
            ):
                raise ValueError("Stale or damaged site results")
        else:
            days = run_site(data, models, site)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(
                dump(
                    {
                        "key": key,
                        "inputs": inputs,
                        "site": site,
                        "days": days,
                        "sha256": hashlib.sha256(dump(days)).hexdigest(),
                    }
                )
            )
            tmp.replace(dest)
        print("Verified", site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    evaluate(args.data, args.models, args.output)
