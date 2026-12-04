"""Content-bound synthetic forecasts and independent controls for the paired experiment."""

from __future__ import annotations

import argparse
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts import shift14_data as data
from scripts.evaluate_latent_resource_graph import short
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.selection_pool import digest
from scripts.selection_snapshots import sha, source_files
from scripts.shift14_plans import menu, simulate_menu

Row = dict[str, Any]
Arrays = dict[str, Array]
HORIZONS = ("H4", "H8")


def sources(*names: str) -> dict[str, str]:
    files = source_files()
    for name in ("shift14_data", "shift14_plans", "shift14_cache", *names):
        p = Path(__file__).with_name(name + ".py")
        files["scripts/" + p.name] = sha(p.read_bytes())
    return files


@lru_cache(maxsize=1)
def version() -> str:
    return sha(dump(sources()))


def request(site: int, tick: int, condition: str) -> ScenarioRequest:
    return data.probe(site, tick, data.observed(site, 0, condition)[:tick])


def key(req: ScenarioRequest) -> str:
    return sha(req.model_dump_json().encode())


def put(path: Path, meta: Row, arrays: Arrays) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            payload: Row = {"checksum": digest(meta, arrays), **arrays}
            np.savez_compressed(f, **payload)
            f.close()
            Path(f.name).replace(path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def get(path: Path, meta: Row, shapes: dict[str, tuple[int, ...]]) -> Arrays:
    with np.load(path, allow_pickle=False) as z:
        if set(z.files) != set(shapes) | {"checksum"}:
            raise ValueError("Wrong cache fields")
        a = {k: z[k] for k in shapes}
        if z["checksum"].item() != digest(meta, a) or any(
            v.shape != shapes[k]
            or v.dtype != np.float64
            or not np.isfinite(v).all()
            or (v < 0).any()
            for k, v in a.items()
        ):
            raise ValueError("Stale or invalid paired cache")
    return a


def predictions(
    root: Path, req: ScenarioRequest, models: Models, *, create: bool = False
) -> Arrays:
    k = key(req)
    path = root / "forecasts" / (k + ".npz")
    meta = {"request": k, "model": models.key, "version": version()}
    if create and not path.exists():
        put(path, meta, simulate_menu(req, models))
    n = len(menu(req))
    return get(path, meta, {"H4": (7, 32, n, 3), "H8": (7, 32, n, 3), "means": (7, n, 16, 3, 8)})


def controls(
    root: Path,
    site: int,
    tick: int,
    condition: str,
    req: ScenarioRequest,
    *,
    fresh: bool = False,
    create: bool = False,
) -> Arrays:
    if condition not in data.CONDITIONS or (fresh and site in data.CAL):
        raise ValueError("Invalid control partition")
    regime = "shift" if condition in ("shift", "both") else "stable"
    if key(request(site, tick, regime)) != key(req):
        raise ValueError("Controls require the same physical decision")
    path = root / ("fresh" if fresh else "controls") / f"{site}-{tick}-{regime}.npz"
    numbers = range(33, 97) if fresh else range(1, 33)
    meta = {"request": key(req), "regime": regime, "first": numbers.start, "version": version()}
    plans = menu(req)
    if create and not path.exists():
        x = np.stack([data.batched(req, site, tick, i, regime, plans) for i in numbers])
        j = (site + tick) % len(x)
        np.testing.assert_array_equal(x[j], data.draw(req, site, tick, numbers[j], regime, plans))
        for p in range(len(plans)):
            check_conservation(req, x[:, p].swapaxes(0, 1))
            np.testing.assert_array_equal(x[:, p, ..., 3], x[:, 0, ..., 3])
        # Store paired, per-unit costs. All physical paths regenerate from the seeds.
        y = {
            h: np.stack([wait_by_unit(r, v[: r.steps]) for v in x.transpose(1, 2, 0, 3, 4)], axis=1)
            for h, r in (("H4", short(req)), ("H8", req))
        }
        put(path, meta, y)
    return get(path, meta, {h: (len(numbers), len(plans), 3) for h in HORIZONS})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--models", type=Path, required=True)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--sites", type=int, nargs="+", choices=data.SITES, default=data.SITES)
    p.add_argument("--cal-controls", action="store_true")
    args = p.parse_args()
    torch.set_num_threads(1)
    models = Models.open(args.models)
    for s in args.sites:
        for c in ("stable",) if s in data.CAL else ("stable", "shift"):
            for t in data.TICKS:
                req = request(s, t, c)
                predictions(args.cache, req, models, create=True)
                if s in data.CAL and args.cal_controls:
                    controls(args.cache, s, t, c, req, create=True)
        if version() != sha(dump(sources())):
            raise ValueError("Forecast source changed during generation")
        print(s, flush=True)
