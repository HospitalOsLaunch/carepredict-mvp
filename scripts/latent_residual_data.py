"""MAIN-H4-10. Paired synthetic worlds with identical observables at each origin."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.latent_bed_turnover_data import CleaningMeter, redate, shifts
from scripts.latent_flow_benchmark import meter
from scripts.latent_resource_training_data import build_request, calendar, plans

TRAIN = range(10100, 10132)
SELECT = range(10200, 10208)
DEV = range(10300, 10320)
WORLDS = ("control", "coupled")
HISTORY = 6


def split(site: int) -> tuple[int, int]:
    if site in TRAIN:
        return 2, 6
    if site in SELECT:
        return 1, 16
    if site in DEV:
        return 1, 128
    raise ValueError("Unknown development site")


@lru_cache(maxsize=4)
def origins(site: int, history: bool) -> tuple[ScenarioRequest, ...]:
    # Different episode streams share only the stable layout within a site.
    return tuple(
        r for r in shifts(site, training=history) if len({s.unit_id for s in r.stays}) == 2
    )


def request(site: int, episode: int = 0, *, history: bool = False) -> ScenarioRequest:
    episodes, _ = split(site)
    if not 0 <= episode < (HISTORY if history else episodes):
        raise ValueError("Unknown origin")
    index = episode if history else HISTORY + episode
    base = origins(site, history)[episode]
    month = 6 if site in TRAIN else 8 if site in SELECT else 10
    at = datetime(2026, month, 1, 8, tzinfo=UTC) + timedelta(days=2 * index)
    raw = redate(base.model_dump(), at - base.origin.at)
    raw["seed"] = site * 16 + index
    for stay in raw["stays"]:
        stay["id"] = f"E{index}-{stay['id']}"
    return build_request(site, index, ScenarioRequest.model_validate(raw))


class LaggedPressure:
    """Synthetic stress test. Pressure during one step can only affect later admissions."""

    def __init__(self) -> None:
        self.offset = np.zeros(2)

    def __call__(
        self, beds: Array, staff: Array, blocked: Array, arrivals: Array, exits: Array
    ) -> Array:
        if beds.shape != (2,):
            raise ValueError("Two wards required")
        current = self.offset
        pressure = np.tanh(
            2 * (1 - 4 * staff / beds) + 6 * blocked / beds + 3 * (arrivals + exits) / beds - 0.5
        )
        self.offset = 0.65 * current - 0.35 * 2 * pressure[::-1]
        return current


def outcomes(req: ScenarioRequest, site: int, index: int, draws: int, *, history: bool) -> Array:
    menu = plans(req)[:1] if history else plans(req)
    paths = np.empty((2, draws, len(menu), 16, 2, 8))
    for i in range(draws):
        seed = site * 10000 + index * 1000 + i
        clock = calendar(req, site, index, i)
        for j, p in enumerate(menu):
            exits, _ = clock.dispatch(p.priority)
            for k, offset in enumerate((None, LaggedPressure())):
                paths[k, i, j], _ = meter(
                    req,
                    p.moves,
                    seed,
                    CleaningMeter(req, p.cleaning, seed),
                    realized_hours=exits,
                    admission_offset=offset,
                )
    return paths


def key(req: ScenarioRequest) -> str:
    h = hashlib.sha256(req.model_dump_json().encode())
    for name in (
        Path(__file__).name,
        "latent_resource_training_data.py",
        "latent_bed_turnover_data.py",
        "latent_flow_benchmark.py",
        "latent_ward_stream.py",
    ):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.hexdigest()


def entries(
    folder: Path, site: int, history: bool
) -> Iterator[tuple[Path, ScenarioRequest, int, int]]:
    episodes, draws = split(site)
    for e in range(HISTORY if history else episodes):
        index = e if history else HISTORY + e
        yield (
            folder / f"{site}-{index}.npz",
            request(site, e, history=history),
            index,
            1 if history else draws,
        )


def read(file: Path, req: ScenarioRequest, world: str, draws: int, history: bool) -> Array:
    with np.load(file, allow_pickle=False) as data:
        paths: Array = data[world]
        if (
            data["key"].item() != key(req)
            or paths.shape != (draws, 1 if history else len(plans(req)), 16, 2, 8)
            or not np.isfinite(paths).all()
            or np.any(paths < 0)
            or data[world + "_sha"].item() != hashlib.sha256(paths.tobytes()).hexdigest()
        ):
            raise ValueError("Stale or invalid paired outcomes")
        return paths


def records(
    folder: Path, site: int, world: str, *, history: bool = False
) -> Iterator[tuple[ScenarioRequest, Array]]:
    if world not in WORLDS:
        raise ValueError("Unknown synthetic world")
    for file, req, _, draws in entries(folder, site, history):
        yield req, read(file, req, world, draws, history)


def corpus(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for site in (*TRAIN, *SELECT, *DEV):
        for history in (True, False):
            for file, req, index, draws in entries(folder, site, history):
                if not file.exists():
                    a, b = outcomes(req, site, index, draws, history=history)
                    tmp = file.with_suffix(".tmp.npz")
                    np.savez_compressed(
                        tmp,
                        key=key(req),
                        control=a,
                        coupled=b,
                        control_sha=hashlib.sha256(a.tobytes()).hexdigest(),
                        coupled_sha=hashlib.sha256(b.tobytes()).hexdigest(),
                    )
                    tmp.replace(file)
                for world in WORLDS:
                    read(file, req, world, draws, history)
        print(site, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    corpus(parser.parse_args().output)
