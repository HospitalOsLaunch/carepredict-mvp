"""Episodes for the twin: exact real replay, week-block bootstrap and aggregate generation.

Augmentation stays anchored on real records: bootstrap episodes reuse whole observed weeks
(arrival sequences, clinical durations, downstream delays) and perturbations (surge,
duration jitter, downstream crisis, bed closures) are explicit, seeded and recorded in the
episode specification. Held-out evaluation uses exact replays of later weeks only.

Every episode starts from an observed state (census and queue at a real hour after the
extraction burn-in), never from an empty hospital: an empty start removes the long stays and
makes the replayed hospital artificially decongested. Replays can carry a tail during which
every policy reverts to usual practice, so that costs pushed past the decision window
(longer stays of hosted patients, for instance) are still counted.

Each patient carries three exogenous uniforms drawn from the episode generator, in a fixed
order, before any simulation: `u_effect` (uncertain effect of an action), `u_signal` (is the
predicted orientation right?) and `u_host` (usual-practice hosting delay). Each episode also
carries the unit clinical medians of past data only, for the downstream-request lever.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .calibrate import (
    QUANTILES,
    PatientRecord,
    RecordSet,
    TwinCalibration,
    clinical_medians,
    destination_probability,
)
from .contract import DESTINATIONS, PROVENANCES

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
    u_signal: float  # common random number: predicted orientation right if < accuracy
    u_host: float  # common random number: quantile of the usual-practice hosting delay


@dataclass(frozen=True, slots=True)
class InitialPatient:
    """A patient present at the episode start: in a bed (host >= 0) or waiting (host = -1).
    Hours are relative to the episode start; remaining durations are exogenous terms."""

    pid: int
    unit_req: int
    host: int
    clinical_left: int
    aval_left: int
    waited: int
    admitted_h: int
    cleared_h: int | None
    u_effect: float
    destination: int
    u_signal: float
    u_host: float


@dataclass(frozen=True)
class Episode:
    arrivals: tuple[tuple[Arrival, ...], ...]  # indexed by hour
    capacity: NDArray[np.int64]  # unit x hour
    warmup_h: int
    label: str
    spec: dict[str, Any] = field(default_factory=dict)
    initial: tuple[InitialPatient, ...] = ()
    decision_end_h: int | None = None  # policies act before this hour; usual practice after
    # median clinical duration per unit from past data only (observable aggregate)
    clinical_median_h: tuple[float, ...] = ()

    @property
    def hours(self) -> int:
        return len(self.arrivals)

    @property
    def decision_end(self) -> int:
        return self.hours if self.decision_end_h is None else self.decision_end_h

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


def _uniforms(rng: np.random.Generator) -> tuple[float, float, float]:
    """Exogenous uniforms of one patient, always drawn in this order: effect, signal, host."""
    return float(rng.random()), float(rng.random()), float(rng.random())


UNKNOWN_DESTINATION_FALLBACK = DESTINATIONS.index("autre")


def destination_drawer(
    records: RecordSet, rng: np.random.Generator
) -> Callable[[PatientRecord], int]:
    """Destination of a record as it is known at the end of `records`: the recorded one for
    a completed stay; for a stay still in progress at the extraction or as-of cutoff (a
    censored record), a draw from the destination shares of the completed stays of its
    requested unit, because a destination is only known at the exit (review R1, minor 4).
    `autre` if no share survives the small-cell suppression. Draws only for censored
    records, in the order of the calls."""
    shares: list[NDArray[np.float64]] = []

    def draw(record: PatientRecord) -> int:
        if not record.censored:
            return record.destination
        if not shares:
            shares.append(destination_probability(records)[0])
        row = shares[0][record.unit]
        if row.sum() <= 0:
            return UNKNOWN_DESTINATION_FALLBACK
        return int(rng.choice(len(row), p=row / row.sum()))

    return draw


def snapshot(
    records: RecordSet,
    hour: int,
    rng: np.random.Generator,
    aval_scale: tuple[float, ...] | None = None,
) -> tuple[InitialPatient, ...]:
    """Observed census and queue at the start of `hour` (abduction of the initial state).

    Remaining durations follow the twin's own clock: a patient admitted at a with clinical c
    and downstream delay v clears at d = a + c and leaves at e = d + v. The destination of a
    stay in progress at the end of `records` is drawn (`destination_drawer`)."""
    if hour < 168 * records.burn_in_weeks:
        raise ValueError("no complete census before the end of the extraction burn-in")
    out: list[InitialPatient] = []
    known = destination_drawer(records, rng)
    for i, r in enumerate(records.records):
        a, d = r.observed_admission_h, r.observed_admission_h + r.clinical_h
        destination = known(r)
        aval = r.aval_h if aval_scale is None else round(r.aval_h * aval_scale[destination])
        e = d + aval
        if a < hour <= e:
            u_effect, u_signal, u_host = _uniforms(rng)
            out.append(
                InitialPatient(
                    pid=-1 - i,
                    unit_req=r.unit,
                    host=r.observed_unit,
                    clinical_left=max(0, d - hour + 1),
                    aval_left=e - max(d, hour - 1),
                    waited=0,
                    admitted_h=a - hour,
                    cleared_h=d - hour if d <= hour - 1 else None,
                    u_effect=u_effect,
                    destination=destination,
                    u_signal=u_signal,
                    u_host=u_host,
                )
            )
        elif r.arrival_h < hour <= a and r.provenance != PROVENANCES.index("programme"):
            u_effect, u_signal, u_host = _uniforms(rng)
            out.append(
                InitialPatient(
                    pid=-1 - i,
                    unit_req=r.unit,
                    host=-1,
                    clinical_left=r.clinical_h,
                    aval_left=aval,
                    waited=hour - r.arrival_h,
                    admitted_h=0,
                    cleared_h=None,
                    u_effect=u_effect,
                    destination=destination,
                    u_signal=u_signal,
                    u_host=u_host,
                )
            )
    return tuple(out)


def _episode(
    raws: list[_Raw],
    capacity: tuple[int, ...],
    hours: int,
    warmup_h: int,
    rng: np.random.Generator,
    label: str,
    spec: dict[str, Any],
    clinical_median_h: tuple[float, ...],
    closures: tuple[tuple[int, int, int, int], ...] = (),
    initial: tuple[InitialPatient, ...] = (),
    decision_end_h: int | None = None,
) -> Episode:
    by_hour: list[list[Arrival]] = [[] for _ in range(hours)]
    raws = sorted(
        raws, key=lambda r: (r.hour, r.unit, r.provenance, r.clinical_h, r.aval_h, r.destination)
    )
    for pid, raw in enumerate(raws):
        if 0 <= raw.hour < hours:
            u_effect, u_signal, u_host = _uniforms(rng)
            by_hour[raw.hour].append(
                Arrival(
                    pid=pid,
                    unit=raw.unit,
                    provenance=raw.provenance,
                    clinical_h=raw.clinical_h,
                    aval_h=raw.aval_h,
                    destination=raw.destination,
                    u_effect=u_effect,
                    u_signal=u_signal,
                    u_host=u_host,
                )
            )
    cap = np.tile(np.asarray(capacity, dtype=np.int64)[:, None], (1, hours))
    for unit, start, end, beds in closures:
        lo, hi = warmup_h + start, min(hours, warmup_h + end)
        cap[unit, lo:hi] = np.maximum(1, cap[unit, lo:hi] - beds)
    if len(clinical_median_h) != len(capacity):
        raise ValueError("one clinical median per unit is required")
    return Episode(
        tuple(tuple(h) for h in by_hour),
        cap,
        warmup_h,
        label,
        spec,
        initial,
        decision_end_h,
        clinical_median_h,
    )


def _raws(
    records: RecordSet, destination: Callable[[PatientRecord], int], shift: int = 0
) -> list[_Raw]:
    return [
        _Raw(r.arrival_h + shift, r.unit, r.provenance, r.clinical_h, r.aval_h, destination(r))
        for r in records.records
    ]


def _window(
    records: RecordSet, start_week: int, weeks: int, warmup_weeks: int, tail_h: int
) -> tuple[RecordSet, int, int]:
    lo = 168 * (start_week - warmup_weeks)
    end = 168 * (start_week + weeks) + tail_h
    if start_week - warmup_weeks < records.burn_in_weeks or end > records.hours:
        raise ValueError("replay window outside the usable recorded weeks")
    return records.window(lo, end), lo, 168 * (warmup_weeks + weeks)


def _past_medians(records: RecordSet, start_h: int, cutoff_h: int | None) -> tuple[float, ...]:
    """Unit clinical medians from stays completed before the episode start (or before an
    earlier `cutoff_h`, e.g. the training cutoff): never from the replayed hours."""
    if cutoff_h is not None and cutoff_h > start_h:
        raise ValueError("clinical medians cannot use stays ending after the episode start")
    return clinical_medians(records, before_h=start_h if cutoff_h is None else cutoff_h)


def replay_episode(
    records: RecordSet,
    start_week: int,
    weeks: int,
    warmup_weeks: int = 0,
    tail_h: int = 0,
    seed: int = 0,
    median_cutoff_h: int | None = None,
) -> Episode:
    """Exact replay of observed weeks from the observed state (abduction of every exogenous
    term), optionally followed by `tail_h` hours under usual practice.

    Unit clinical medians use stays completed before the episode start, or before
    `median_cutoff_h` (an hour of `records`, at most the episode start) when given."""
    window, lo, decision_end = _window(records, start_week, weeks, warmup_weeks, tail_h)
    medians = _past_medians(records, lo, median_cutoff_h)
    rng = np.random.default_rng(seed)
    spec = {"source": "replay", "start_week": start_week, "weeks": weeks, "tail_h": tail_h}
    return _episode(
        _raws(window, destination_drawer(records, rng)),
        records.capacity,
        window.hours,
        168 * warmup_weeks,
        rng,
        f"replay:w{start_week}+{weeks}",
        spec,
        medians,
        initial=snapshot(records, lo, rng),
        decision_end_h=decision_end,
    )


def stressed_replay(
    records: RecordSet,
    start_week: int,
    weeks: int,
    perturbation: Perturbation,
    warmup_weeks: int = 0,
    tail_h: int = 0,
    seed: int = 0,
    median_cutoff_h: int | None = None,
) -> Episode:
    """Observed weeks under an explicit stress; downstream delays of the patients already
    present are scaled too. Clinical medians as in `replay_episode` (past, unperturbed)."""
    window, lo, decision_end = _window(records, start_week, weeks, warmup_weeks, tail_h)
    medians = _past_medians(records, lo, median_cutoff_h)
    rng = np.random.default_rng(seed)
    warmup = 168 * warmup_weeks
    initial = snapshot(records, lo, rng, perturbation.aval_scale)
    raws = _perturb(
        _raws(window, destination_drawer(records, rng)), perturbation, warmup, window.hours, rng
    )
    spec = {
        "source": "replay_stressed",
        "start_week": start_week,
        "tail_h": tail_h,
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
        medians,
        perturbation.closures,
        initial,
        decision_end,
    )


def bootstrap_episode(
    records: RecordSet,
    rng: np.random.Generator,
    weeks: int,
    warmup_weeks: int = 1,
    perturbation: Perturbation | None = None,
    last_week: int | None = None,
) -> Episode:
    """Observed weeks drawn with replacement after the burn-in (and before `last_week`),
    started from the observed state at the first drawn week, then perturbed. `records` are
    training records: the unit clinical medians come from all their completed stays."""
    perturbation = perturbation or Perturbation()
    total = weeks + warmup_weeks
    high = records.weeks if last_week is None else last_week
    if high <= records.burn_in_weeks:
        raise ValueError("no usable week to draw after the burn-in")
    drawn = [int(w) for w in rng.integers(records.burn_in_weeks, high, size=total)]
    raws: list[_Raw] = []
    known = destination_drawer(records, rng)
    for slot, week in enumerate(drawn):
        window = records.window(168 * week, 168 * (week + 1))
        raws.extend(_raws(window, known, shift=168 * slot))
    hours, warmup = 168 * total, 168 * warmup_weeks
    initial = snapshot(records, 168 * drawn[0], rng, perturbation.aval_scale)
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
        clinical_medians(records),
        perturbation.closures,
        initial,
    )


def _draw_quantile(rng: np.random.Generator, grid: NDArray[np.float64]) -> float:
    return float(np.interp(rng.uniform(QUANTILES[0], QUANTILES[-1]), QUANTILES, grid))


def parametric_episode(
    calibration: TwinCalibration,
    rng: np.random.Generator,
    weeks: int,
    warmup_weeks: int = 1,
    perturbation: Perturbation | None = None,
    initial: tuple[InitialPatient, ...] = (),
) -> Episode:
    """Generate from aggregates only (usable outside the enclave). Without an `initial`
    census the hospital starts empty: use several warm-up weeks then. The unit clinical
    medians are the calibration's (training aggregates)."""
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
        calibration.clinical_median_h,
        perturbation.closures,
        initial,
    )
