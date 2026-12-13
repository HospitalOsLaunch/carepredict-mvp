"""Episodes for the twin: exact real replay, week-block bootstrap and aggregate generation.

Augmentation stays anchored on real records: bootstrap episodes reuse whole observed weeks
(arrival sequences, clinical durations, downstream delays) and perturbations (surge,
duration jitter, downstream crisis, bed closures) are explicit, seeded and recorded in the
episode specification. Held-out evaluation uses exact replays of later weeks only.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .calibrate import QUANTILES, RecordSet, TwinCalibration
from .contract import DESTINATIONS

FAMILIES = ("nominal", "epidemie", "crise_aval", "fermeture_lits")


@dataclass(frozen=True, slots=True)
class Arrival:
    pid: int
    unit: int
    provenance: int
    clinical_h: int
    aval_h: int
    destination: int
    u_effect: float  # common random number for the uncertain effect of an action


@dataclass(frozen=True)
class Episode:
    arrivals: tuple[tuple[Arrival, ...], ...]  # indexed by hour
    capacity: NDArray[np.int64]  # unit x hour
    warmup_h: int
    label: str
    spec: dict[str, Any] = field(default_factory=dict)

    @property
    def hours(self) -> int:
        return len(self.arrivals)

    @property
    def units(self) -> int:
        return int(self.capacity.shape[0])


@dataclass(frozen=True)
class Perturbation:
    family: str = "nominal"
    arrival_scale: float = 1.0
    surge: tuple[int, int, float] | None = None  # start_h, end_h, extra scale
    los_sigma: float = 0.0
    los_scale: float = 1.0
    aval_scale: tuple[float, ...] = tuple(1.0 for _ in DESTINATIONS)
    closures: tuple[tuple[int, int, int, int], ...] = ()  # unit, start_h, end_h, beds

    def scale_at(self, hour: int) -> float:
        scale = self.arrival_scale
        if self.surge and self.surge[0] <= hour < self.surge[1]:
            scale *= self.surge[2]
        return scale


def sample_perturbation(rng: np.random.Generator, units: int, hours: int) -> Perturbation:
    family = str(rng.choice(FAMILIES, p=[0.3, 0.25, 0.25, 0.2]))
    base = Perturbation(
        family=family,
        arrival_scale=float(rng.uniform(0.92, 1.08)),
        los_sigma=float(rng.uniform(0.05, 0.2)),
    )
    if family == "epidemie":
        start = int(rng.integers(0, max(1, hours - 72)))
        surge = (start, start + int(rng.integers(72, 240)), float(rng.uniform(1.15, 1.45)))
        return replace(base, surge=surge, los_scale=float(rng.uniform(1.0, 1.1)))
    if family == "crise_aval":
        scale = [1.0] * len(DESTINATIONS)
        for name in ("smr", "ehpad", "had"):
            scale[DESTINATIONS.index(name)] = float(rng.uniform(1.3, 2.0))
        return replace(base, aval_scale=tuple(scale))
    if family == "fermeture_lits":
        unit = int(rng.integers(units))
        start = int(rng.integers(0, max(1, hours - 48)))
        closure = (unit, start, start + int(rng.integers(48, 168)), int(rng.integers(2, 5)))
        return replace(base, closures=(closure,))
    return base


@dataclass(slots=True)
class _Raw:
    hour: int
    unit: int
    provenance: int
    clinical_h: int
    aval_h: int
    destination: int


def _perturb(
    raws: list[_Raw], perturbation: Perturbation, offset: int, hours: int, rng: np.random.Generator
) -> list[_Raw]:
    out: list[_Raw] = []
    for raw in raws:
        scale = perturbation.scale_at(raw.hour - offset)
        copies = int(scale) + int(rng.random() < scale - int(scale))
        for copy in range(copies):
            hour = (
                raw.hour
                if copy == 0
                else int(np.clip(raw.hour + rng.integers(-2, 3), 0, hours - 1))
            )
            jitter = float(np.exp(rng.normal(0.0, perturbation.los_sigma)))
            clinical = max(1, round(raw.clinical_h * perturbation.los_scale * jitter))
            aval = max(0, round(raw.aval_h * perturbation.aval_scale[raw.destination]))
            out.append(_Raw(hour, raw.unit, raw.provenance, clinical, aval, raw.destination))
    return out


def _episode(
    raws: list[_Raw],
    capacity: tuple[int, ...],
    hours: int,
    warmup_h: int,
    rng: np.random.Generator,
    label: str,
    spec: dict[str, Any],
    closures: tuple[tuple[int, int, int, int], ...] = (),
) -> Episode:
    by_hour: list[list[Arrival]] = [[] for _ in range(hours)]
    raws = sorted(raws, key=lambda r: (r.hour, r.unit, r.provenance, r.clinical_h, r.aval_h))
    for pid, raw in enumerate(raws):
        if 0 <= raw.hour < hours:
            by_hour[raw.hour].append(
                Arrival(
                    pid=pid,
                    unit=raw.unit,
                    provenance=raw.provenance,
                    clinical_h=raw.clinical_h,
                    aval_h=raw.aval_h,
                    destination=raw.destination,
                    u_effect=float(rng.random()),
                )
            )
    cap = np.tile(np.asarray(capacity, dtype=np.int64)[:, None], (1, hours))
    for unit, start, end, beds in closures:
        lo, hi = warmup_h + start, min(hours, warmup_h + end)
        cap[unit, lo:hi] = np.maximum(1, cap[unit, lo:hi] - beds)
    return Episode(tuple(tuple(h) for h in by_hour), cap, warmup_h, label, spec)


def _raws(records: RecordSet, shift: int = 0) -> list[_Raw]:
    return [
        _Raw(r.arrival_h + shift, r.unit, r.provenance, r.clinical_h, r.aval_h, r.destination)
        for r in records.records
    ]


def replay_episode(
    records: RecordSet, start_week: int, weeks: int, warmup_weeks: int = 1, seed: int = 0
) -> Episode:
    """Exact replay of observed weeks (abduction: exogenous terms are the observed ones)."""
    if start_week < warmup_weeks or start_week + weeks > records.weeks:
        raise ValueError("replay window outside the recorded weeks")
    lo = 168 * (start_week - warmup_weeks)
    window = records.window(lo, 168 * (start_week + weeks))
    return _episode(
        _raws(window),
        records.capacity,
        window.hours,
        168 * warmup_weeks,
        np.random.default_rng(seed),
        f"replay:w{start_week}+{weeks}",
        {"source": "replay", "start_week": start_week, "weeks": weeks, "seed": seed},
    )


def stressed_replay(
    records: RecordSet,
    start_week: int,
    weeks: int,
    perturbation: Perturbation,
    warmup_weeks: int = 1,
    seed: int = 0,
) -> Episode:
    """Observed weeks under an explicit stress; the warm-up weeks stay as observed except
    for duration and downstream perturbations, which apply to every stay."""
    if start_week < warmup_weeks or start_week + weeks > records.weeks:
        raise ValueError("replay window outside the recorded weeks")
    window = records.window(168 * (start_week - warmup_weeks), 168 * (start_week + weeks))
    rng = np.random.default_rng(seed)
    warmup = 168 * warmup_weeks
    raws = _perturb(_raws(window), perturbation, warmup, window.hours, rng)
    spec = {
        "source": "replay_stressed",
        "start_week": start_week,
        "perturbation": asdict(perturbation),
    }
    return _episode(
        raws,
        records.capacity,
        window.hours,
        warmup,
        rng,
        f"replay:{perturbation.family}",
        spec,
        perturbation.closures,
    )


def bootstrap_episode(
    records: RecordSet,
    rng: np.random.Generator,
    weeks: int,
    warmup_weeks: int = 1,
    perturbation: Perturbation | None = None,
) -> Episode:
    """Concatenate observed weeks drawn with replacement, then apply a perturbation."""
    perturbation = perturbation or Perturbation()
    total = weeks + warmup_weeks
    drawn = [int(w) for w in rng.integers(0, records.weeks, size=total)]
    raws: list[_Raw] = []
    for slot, week in enumerate(drawn):
        window = records.window(168 * week, 168 * (week + 1))
        raws.extend(_raws(window, shift=168 * slot))
    hours, warmup = 168 * total, 168 * warmup_weeks
    raws = _perturb(raws, perturbation, warmup, hours, rng)
    spec = {"source": "bootstrap", "weeks_drawn": drawn, "perturbation": asdict(perturbation)}
    return _episode(
        raws,
        records.capacity,
        hours,
        warmup,
        rng,
        f"bootstrap:{perturbation.family}",
        spec,
        perturbation.closures,
    )


def _draw_quantile(rng: np.random.Generator, grid: NDArray[np.float64]) -> float:
    return float(np.interp(rng.uniform(QUANTILES[0], QUANTILES[-1]), QUANTILES, grid))


def parametric_episode(
    calibration: TwinCalibration,
    rng: np.random.Generator,
    weeks: int,
    warmup_weeks: int = 1,
    perturbation: Perturbation | None = None,
) -> Episode:
    """Generate from aggregates only (usable outside the enclave)."""
    perturbation = perturbation or Perturbation()
    total = weeks + warmup_weeks
    hours, warmup = 168 * total, 168 * warmup_weeks
    n_prov, units, _ = calibration.arrival_rate.shape
    raws: list[_Raw] = []
    for hour in range(hours):
        for p in range(n_prov):
            for u in range(units):
                for _ in range(int(rng.poisson(calibration.arrival_rate[p, u, hour % 168]))):
                    clinical = _draw_quantile(rng, calibration.clinical_quantiles[u, p])
                    dest = int(
                        rng.choice(len(DESTINATIONS), p=calibration.destination_probability[u])
                    )
                    aval = _draw_quantile(rng, calibration.aval_quantiles[dest])
                    if np.isnan(clinical) or np.isnan(aval):
                        continue
                    raws.append(
                        _Raw(hour, u, p, max(1, round(clinical)), max(0, round(aval)), dest)
                    )
    raws = _perturb(raws, perturbation, warmup, hours, rng)
    spec = {"source": "parametric", "perturbation": asdict(perturbation)}
    return _episode(
        raws,
        calibration.capacity,
        hours,
        warmup,
        rng,
        f"parametric:{perturbation.family}",
        spec,
        perturbation.closures,
    )
