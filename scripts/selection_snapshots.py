"""Reproducible as-of expert forecasts. No control outcomes or regime labels are read here."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.intrashift_stream import Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import Interval, Observation
from scripts.selection_data import SITES, TICKS, WARM, observed, origin, probe, receipt
from scripts.selection_pool import Pool, snapshot

Row = dict[str, Any]


def sha(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def source_files() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    scripts = root / "scripts"
    files = [*scripts.glob("*latent*.py"), *(root / "src/hospitalos/latent_world").glob("*.py")]
    files += [
        scripts / (name + ".py")
        for name in (
            "intrashift_stream",
            "intrashift_data",
            "intrashift_mixture",
            "regime_replay",
            "replay_intrashift",
            "selection_data",
            "selection_pool",
            "selection_snapshots",
        )
    ]
    return {str(p.relative_to(root)): sha(p.read_bytes()) for p in sorted(files)}


def delivered(
    site: int, day: int, at: datetime, after: datetime | None = None
) -> Observation | None:
    path = observed(site, day)
    rows = []
    for j in range(len(path)):
        dates = receipt(site, day, j)
        if dates is not None and dates[1] <= at and (after is None or dates[1] > after):
            rows.append(
                Interval(index=j, released=dates[0], recorded=dates[1], row=path[j].tolist())
            )
    if not rows:
        return None
    return Observation(executed="no_op", intervals=sorted(rows, key=lambda x: x.recorded))


def snapshots(
    site: int, models: Models, folder: Path, *, create: bool = False
) -> Iterator[tuple[int, ScenarioRequest, Pool]]:
    if site not in SITES:
        raise ValueError("Unknown development site")
    with closing(Stream(":memory:", models)) as stream:
        previous = None
        for tick in TICKS:
            req = probe(site, tick, observed(site, 0)[:tick])
            for day in range(-WARM, 1):
                block = delivered(site, day, req.origin.at, previous)
                if block is not None:
                    stream.append_many(
                        origin(site, day),
                        block.executed,
                        [
                            (x.index, np.asarray(x.row), x.released, x.recorded)
                            for x in block.intervals
                        ],
                    )
            previous = req.origin.at
            path = folder / f"{site}-{tick}.npz"
            if create and not path.exists():
                Pool(req, models, stream).save(path)
            pool = Pool.load(path, req, models.key)
            if snapshot(req, stream) != pool.info:
                raise ValueError("Stale expert forecast or changed receipt history")
            yield tick, req, pool


def manifest(models: Models, folder: Path, *, create: bool = False) -> Row:
    path = folder / "protocol.json"
    spec = {
        "scope": "synthetic_development",
        "bundle": models.key,
        "sources": source_files(),
        "sites": list(SITES),
        "ticks": list(TICKS),
    }
    if create and not path.exists():
        path.write_bytes(dump(spec))
    if path.read_bytes() != dump(spec):
        raise ValueError("New model or forecast sources require a fresh snapshot directory")
    return spec


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sites", nargs="+", type=int, choices=SITES, default=list(SITES))
    args = parser.parse_args()
    torch.set_num_threads(1)
    models = Models.open(args.models)
    args.output.mkdir(parents=True, exist_ok=True)
    spec = manifest(models, args.output, create=True)
    for site in args.sites:
        list(snapshots(site, models, args.output, create=True))
        if source_files() != spec["sources"]:
            raise ValueError("Forecast sources changed during generation")
        print(site, flush=True)
