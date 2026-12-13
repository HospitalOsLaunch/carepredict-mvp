"""From pseudonymized stays to twin patient records and an aggregate-only calibration.

Structural reading of one stay (abduction step of the counterfactual):
- exogenous: arrival hour, provenance, requested unit, clinical duration (admission ->
  medical discharge decision), destination, downstream delay observed under usual practice;
- endogenous, recomputed by the twin: wait before a bed, hosting unit, actual exit hour.

The calibration file only holds cell rates and trimmed quantiles computed on cells of at
least k stays (coarser pooling otherwise): it can leave the enclave subject to the partner's
small-count rule, unlike the records themselves.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .contract import DESTINATIONS, PROVENANCES, StayExport

# Fixed standard-time offset of the site (CET, no daylight saving) for the hour grid: a
# whole-week pseudonymization shift then moves every instant by whole grid weeks, so the
# records (and every result) do not depend on the secret shift. Local summer time is one
# hour ahead of this grid; profiles are fitted and used on the same grid.
STANDARD = dt.timezone(dt.timedelta(hours=1), "CET")
QUANTILES = np.linspace(0.025, 0.975, 39)
MIN_QUANTILE_N = 20
PROGRAMME = PROVENANCES.index("programme")


@dataclass(frozen=True, slots=True)
class PatientRecord:
    arrival_h: int
    unit: int
    provenance: int
    clinical_h: int
    aval_h: int
    destination: int
    observed_admission_h: int
    observed_exit_h: int
    observed_unit: int
    censored: bool = False  # still present at extraction (or as-of cutoff): exit is a bound


@dataclass(frozen=True, slots=True)
class RecordSet:
    """Hour-indexed records of one site; hour 0 is a local Monday 00:00.

    The first `burn_in_weeks` weeks are left-truncated (stays admitted before the extraction
    start are missing): they feed arrival statistics, never an initial census."""

    records: tuple[PatientRecord, ...]
    capacity: tuple[int, ...]
    units: tuple[str, ...]
    origin: dt.datetime
    hours: int
    burn_in_weeks: int = 2

    @property
    def weeks(self) -> int:
        return self.hours // 168

    def window(self, start_h: int, end_h: int) -> RecordSet:
        """Records arriving in [start_h, end_h), re-indexed so that start_h becomes 0."""
        if start_h % 168:
            raise ValueError("windows start on a week boundary")
        shifted = tuple(
            PatientRecord(
                arrival_h=r.arrival_h - start_h,
                unit=r.unit,
                provenance=r.provenance,
                clinical_h=r.clinical_h,
                aval_h=r.aval_h,
                destination=r.destination,
                observed_admission_h=r.observed_admission_h - start_h,
                observed_exit_h=r.observed_exit_h - start_h,
                observed_unit=r.observed_unit,
                censored=r.censored,
            )
            for r in self.records
            if start_h <= r.arrival_h < end_h
        )
        return RecordSet(
            records=shifted,
            capacity=self.capacity,
            units=self.units,
            origin=self.origin + dt.timedelta(hours=start_h),
            hours=end_h - start_h,
            burn_in_weeks=max(0, self.burn_in_weeks - start_h // 168),
        )


def _hours(value: dt.datetime, origin: dt.datetime) -> int:
    return int((value - origin).total_seconds() // 3600)


def as_of(export: StayExport, cutoff: dt.datetime) -> StayExport:
    """The export as it would have been extracted at `cutoff` (strict temporal split): later
    stays disappear, later decisions and exits become unknown (right-censored)."""
    stays = []
    for s in export.stays:
        if s.admission >= cutoff:  # not yet in a bed at the cutoff: unknown admission
            continue
        stays.append(
            replace(
                s,
                decision=s.decision if s.decision and s.decision < cutoff else None,
                exit=s.exit if s.exit and s.exit < cutoff else None,
            )
        )
    return replace(export, stays=tuple(stays), extraction_end=cutoff)


def to_records(export: StayExport, burn_in_weeks: int = 2) -> RecordSet:
    """Hourly records on a standard-time grid starting on a Monday at midnight.

    Invariant to the pseudonymization key and shift: units are ordered by capacity (then
    label) and records canonically, so labels and stay order cannot change any result."""
    units = tuple(sorted(export.units, key=lambda u: (-export.capacity[u], u)))
    index = {unit: i for i, unit in enumerate(units)}
    # Monday on or before the first arrival plus one hour: drops at most one hour of data
    # instead of a whole week when the export starts at local midnight in summer time
    first = (min(s.arrival for s in export.stays) + dt.timedelta(hours=1)).astimezone(STANDARD)
    monday = (first - dt.timedelta(days=first.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    origin = monday.astimezone(dt.UTC)
    records = []
    end_h = _hours(export.extraction_end, origin)
    for s in export.stays:
        admission = _hours(s.admission, origin)
        exit_ = _hours(s.exit, origin) if s.exit else max(end_h, admission + 1)
        decision = _hours(s.decision, origin) if s.decision else exit_
        records.append(
            PatientRecord(
                arrival_h=_hours(s.arrival, origin),
                unit=index[s.unit_requested],
                provenance=PROVENANCES.index(s.provenance),
                clinical_h=max(1, decision - admission),
                aval_h=max(0, exit_ - decision),
                destination=DESTINATIONS.index(s.destination),
                observed_admission_h=admission,
                observed_exit_h=max(exit_, admission + 1),
                observed_unit=index[s.unit_admitted],
                censored=s.exit is None,
            )
        )
    hours = 168 * (end_h // 168)  # complete weeks before the extraction end only
    kept = tuple(
        sorted(
            (r for r in records if 0 <= r.arrival_h < hours),
            key=lambda r: (
                r.arrival_h,
                r.unit,
                r.provenance,
                r.clinical_h,
                r.aval_h,
                r.destination,
                r.observed_admission_h,
                r.observed_exit_h,
                r.observed_unit,
                r.censored,
            ),
        )
    )
    if hours < 168 * (burn_in_weeks + 2):
        raise ValueError("at least burn-in plus two complete weeks of stays are required")
    return RecordSet(
        records=kept,
        capacity=tuple(export.capacity[u] for u in units),
        units=units,
        origin=origin,
        hours=hours,
        burn_in_weeks=burn_in_weeks,
    )


def observed_occupancy(records: RecordSet) -> NDArray[np.int64]:
    """Hourly census per hosting unit implied by the observed stays (unit x hour)."""
    census = np.zeros((len(records.units), records.hours), dtype=np.int64)
    for r in records.records:
        start, end = max(0, r.observed_admission_h), min(records.hours, r.observed_exit_h)
        if start < end:
            census[r.observed_unit, start:end] += 1
    return census


CALIBRATION_SCHEMA = "HOSPITALOS_TWIN_CALIBRATION_2"


@dataclass(frozen=True)
class TwinCalibration:
    capacity: tuple[int, ...]
    arrival_rate: NDArray[np.float64]  # provenance x unit x hour-of-week, stays per hour
    clinical_quantiles: NDArray[np.float64]  # unit x provenance x quantile, hours
    aval_quantiles: NDArray[np.float64]  # destination x quantile, hours
    destination_probability: NDArray[np.float64]  # unit x destination
    k_min: int
    weeks: int
    pooled_cells: dict[str, int]
    clinical_median_h: tuple[float, ...] = ()  # per requested unit, completed stays only

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": CALIBRATION_SCHEMA,
            "content": "aggregates only; cells below k pooled to coarser levels",
            "capacity": list(self.capacity),
            "arrival_rate": self.arrival_rate.round(6).tolist(),
            "clinical_quantiles": self.clinical_quantiles.round(3).tolist(),
            "aval_quantiles": self.aval_quantiles.round(3).tolist(),
            "destination_probability": self.destination_probability.round(6).tolist(),
            "clinical_median_h": [round(m, 3) for m in self.clinical_median_h],
            "quantile_levels": QUANTILES.round(4).tolist(),
            "k_min": self.k_min,
            "weeks": self.weeks,
            "pooled_cells": self.pooled_cells,
            "provenances": list(PROVENANCES),
            "destinations": list(DESTINATIONS),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> TwinCalibration:
        if payload.get("schema") != CALIBRATION_SCHEMA:
            raise ValueError("unknown calibration schema")
        return cls(
            capacity=tuple(int(c) for c in payload["capacity"]),
            arrival_rate=np.asarray(payload["arrival_rate"], dtype=np.float64),
            clinical_quantiles=np.asarray(payload["clinical_quantiles"], dtype=np.float64),
            aval_quantiles=np.asarray(payload["aval_quantiles"], dtype=np.float64),
            destination_probability=np.asarray(
                payload["destination_probability"], dtype=np.float64
            ),
            k_min=int(payload["k_min"]),
            weeks=int(payload["weeks"]),
            pooled_cells={str(k): int(v) for k, v in payload["pooled_cells"].items()},
            clinical_median_h=tuple(float(m) for m in payload["clinical_median_h"]),
        )

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1) + "\n")

    @classmethod
    def load(cls, path: Path) -> TwinCalibration:
        return cls.from_json(json.loads(path.read_text()))


def _quantiles(values: list[float], *fallbacks: list[float]) -> tuple[NDArray[np.float64], bool]:
    for pooled, candidate in enumerate((values, *fallbacks)):
        if len(candidate) >= MIN_QUANTILE_N:
            return np.quantile(np.asarray(candidate, dtype=np.float64), QUANTILES), pooled > 0
    return np.full(len(QUANTILES), np.nan), True


def calibrate(records: RecordSet, k_min: int = 5) -> TwinCalibration:
    units, weeks = len(records.units), records.weeks
    n_prov, n_dest = len(PROVENANCES), len(DESTINATIONS)
    counts = np.zeros((n_prov, units, 168))
    for r in records.records:
        counts[r.provenance, r.unit, r.arrival_h % 168] += 1
    # rate = level x hour-of-day profile x day-of-week profile; each profile comes from the
    # finest block whose every cell holds at least k stays, so pooling preserves totals.
    by_hod = counts.reshape(n_prov, units, 7, 24).sum(axis=2)
    by_dow = counts.reshape(n_prov, units, 7, 24).sum(axis=3)
    pooled = {"profile_unit": 0, "profile_provenance": 0, "profile_site": 0, "profile_flat": 0}
    pooled["level_below_k"] = 0

    def profile(block: NDArray[np.float64], *coarser: NDArray[np.float64]) -> NDArray[np.float64]:
        names = ("profile_unit", "profile_provenance", "profile_site")
        for name, candidate in zip(names, (block, *coarser), strict=False):
            if candidate.min() >= k_min:
                pooled[name] += 1
                out: NDArray[np.float64] = candidate / candidate.mean()
                return out
        pooled["profile_flat"] += 1
        return np.ones_like(block)

    rate = np.zeros((n_prov, units, 168))
    for p in range(n_prov):
        for u in range(units):
            total = counts[p, u].sum()
            if total < k_min:
                pooled["level_below_k"] += 1
                continue
            hod = profile(by_hod[p, u], by_hod[p].sum(axis=0), by_hod.sum(axis=(0, 1)))
            dow = profile(by_dow[p, u], by_dow[p].sum(axis=0), by_dow.sum(axis=(0, 1)))
            rate[p, u] = total / (168 * weeks) * np.outer(dow, hod).reshape(168)
    complete = [r for r in records.records if not r.censored]  # censored durations are bounds
    clinical = np.zeros((units, n_prov, len(QUANTILES)))
    every = [float(r.clinical_h) for r in complete]
    pooled["clinical"] = 0
    for u in range(units):
        unit_values = [float(r.clinical_h) for r in complete if r.unit == u]
        for p in range(n_prov):
            cell = [float(r.clinical_h) for r in complete if (r.unit, r.provenance) == (u, p)]
            clinical[u, p], was_pooled = _quantiles(cell, unit_values, every)
            pooled["clinical"] += int(was_pooled)
    aval = np.zeros((n_dest, len(QUANTILES)))
    all_aval = [float(r.aval_h) for r in complete]
    pooled["aval"] = 0
    for d in range(n_dest):
        cell = [float(r.aval_h) for r in complete if r.destination == d]
        aval[d], was_pooled = _quantiles(cell, all_aval)
        pooled["aval"] += int(was_pooled)
    probability, pooled["destination"] = destination_probability(records, k_min)
    return TwinCalibration(
        capacity=records.capacity,
        arrival_rate=rate,
        clinical_quantiles=clinical,
        aval_quantiles=aval,
        destination_probability=probability,
        k_min=k_min,
        weeks=weeks,
        pooled_cells=pooled,
        clinical_median_h=clinical_medians(records, k_min=k_min),
    )


def destination_probability(records: RecordSet, k_min: int = 5) -> tuple[NDArray[np.float64], int]:
    """Destination shares per requested unit (unit x destination) and the number of units
    pooled over the site.

    Completed stays only: the destination of a stay still in progress at the extraction (or
    as-of cutoff) is only known at its exit, after that date (review R1, minor 4). Cells
    under `k_min` stays are suppressed; a unit with fewer than `k_min` kept stays gets the
    site distribution."""
    units, n_dest = len(records.units), len(DESTINATIONS)
    counts = np.zeros((units, n_dest))
    for r in records.records:
        if not r.censored:
            counts[r.unit, r.destination] += 1
    site = counts.sum(axis=0)
    probability = np.zeros_like(counts)
    pooled = 0
    for u in range(units):
        row = np.where(counts[u] >= k_min, counts[u], 0.0)
        if row.sum() < k_min:
            row = np.where(site >= k_min, site, 0.0)
            pooled += 1
        probability[u] = row / max(row.sum(), 1.0)
    return probability, pooled


def clinical_medians(
    records: RecordSet, before_h: int | None = None, k_min: int = 5
) -> tuple[float, ...]:
    """Median clinical duration (admission -> medical discharge decision) per requested unit.

    Past data only: completed stays (a censored duration is a bound), and, when `before_h`
    is given, only those whose observed exit precedes that hour on the records' grid. A unit
    with fewer than `k_min` such stays gets the median pooled over every unit."""
    complete = [
        r
        for r in records.records
        if not r.censored and (before_h is None or r.observed_exit_h < before_h)
    ]
    if len(complete) < k_min:
        raise ValueError("fewer than k completed stays to estimate unit clinical medians")
    pooled = float(np.median([r.clinical_h for r in complete]))
    medians = []
    for u in range(len(records.units)):
        values = [r.clinical_h for r in complete if r.unit == u]
        medians.append(float(np.median(values)) if len(values) >= k_min else pooled)
    return tuple(medians)


def _hosting_waits(records: RecordSet) -> list[int]:
    """Observed waits arrival -> admission of unscheduled stays hosted outside their unit."""
    return [
        r.observed_admission_h - r.arrival_h
        for r in records.records
        if r.observed_unit != r.unit and r.provenance != PROGRAMME
    ]


def usual_hosting_delay(records: RecordSet, k_min: int = 5) -> int | None:
    """Median observed wait before hosting outside the requested unit (usual practice)."""
    waits = _hosting_waits(records)
    if len(waits) < k_min:
        return None
    return max(1, round(float(np.median(waits))))


def hosting_delay_quantiles(records: RecordSet, k_min: int = 5) -> tuple[float, ...]:
    """Trimmed quantile grid, at the levels `QUANTILES`, of the observed waits before hosting
    outside the requested unit: the twin draws each patient's usual-practice hosting delay
    from it (`TwinConfig.hosting_delay_quantiles`). Fit on training records only. Empty when
    fewer than `k_min` hosted stays are observed."""
    waits = _hosting_waits(records)
    if len(waits) < k_min:
        return ()
    grid = np.quantile(np.asarray(waits, dtype=np.float64), QUANTILES)
    return tuple(round(float(v), 3) for v in grid)
