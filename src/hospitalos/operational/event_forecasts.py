"""As-of empirical event forecasts for the shared operational state.

An hourly record is one *complete observed exposure*, including explicit zeroes.
Arrival counts and workload (care minutes) cover [start, end); downstream is the
available place count at end. Reinforcement is one iff the scheduled person was
observed present for the entire [start, end) slot; partial attendance is zero
for this full-slot outcome and missing attendance is unlabelled.
For transport and cleaning, [start, end] is follow-up
from the actual start and observed distinguishes completion from right censoring.
The product-limit estimate assumes non-informative censoring within each stratum.
Hour strata may fall back to the same hospital, unit and observed context over
all hours; an unseen unit abstains. Sample IDs are scoped to hospital, unit and
target. Input histories and current contexts require the same measurement policy.

The input-only background_workload label measures additive staff-minutes in the
ward, outside the origin cohort, without consuming modeled beds or requiring
simultaneous staff. The adapter must measure this partition independently.
background_origin identifies the cut defining the historical cohort. Total
ward workload and measured background cannot substitute for each other.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby
from math import fsum, isclose, isfinite
from types import MappingProxyType
from typing import Annotated, Literal, Self, get_args
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, StrictInt, computed_field, field_validator, model_validator

from .contract import Closed, Identifier, Nonnegative, instant

Target = Literal["arrivals", "transport", "cleaning", "downstream", "reinforcement", "workload"]
RecordTarget = Target | Literal["background_workload"]
_DURATIONS = {"transport", "cleaning"}
_PARIS = ZoneInfo("Europe/Paris")
_HOUR = timedelta(hours=1)


class EventRecord(Closed):
    """One versioned label. The sample ID must remain stable across revisions."""

    sample_id: Identifier
    unit_id: Identifier
    hospital_id: Identifier = "local"
    target: RecordTarget
    # Historical cohort cut for separately measured staff-minutes outside that cohort.
    background_origin: datetime | None = None
    start: datetime
    end: datetime
    available_at: datetime
    value: Nonnegative | None = None
    observed: StrictBool = True
    revision: Annotated[StrictInt, Field(ge=1)] = 1
    withdrawn: StrictBool = False
    context: Identifier = "all"
    context_available_at: datetime | None = None

    @field_validator("start", "end", "available_at", "context_available_at", "background_origin")
    @classmethod
    def aware(cls, v: datetime | None) -> datetime | None:
        return None if v is None else instant(v)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.end < self.start or self.available_at < self.end:
            raise ValueError("A label can only be available after its measured follow-up")
        if self.context != "all" and self.context_available_at is None:
            raise ValueError("A stratifying context requires a receipt")
        if self.context_available_at is not None and self.context_available_at > self.start:
            raise ValueError("The historical context must be available at exposure start")
        if self.target == "background_workload":
            cut = self.background_origin
            if (
                cut is None
                or cut != _whole_hour(cut)
                or not cut <= self.start < cut + 24 * _HOUR
                or self.context == "all"
                or self.context_available_at is None
                or self.context_available_at > cut
            ):
                raise ValueError(
                    "Background demand needs an explicit historical cohort origin and context"
                )
        elif self.background_origin is not None:
            raise ValueError(
                "Only the separately measured background is indexed by a cohort origin"
            )
        if self.withdrawn:
            if self.value is not None:
                raise ValueError("Withdrawn labels cannot contribute a value")
            return self
        if self.target in _DURATIONS:
            if self.value is not None or (self.observed and self.end == self.start):
                raise ValueError("A completed duration is positive and is derived from timestamps")
            return self
        if self.end - self.start != _HOUR or self.start != _whole_hour(self.start):
            raise ValueError("Hourly labels require a complete clock hour")
        if not self.observed or self.value is None:
            raise ValueError("Missing observations cannot be entered as hourly labels")
        if self.target in {"arrivals", "downstream"} and not self.value.is_integer():
            raise ValueError("Count labels must be integers")
        if self.target == "reinforcement" and self.value not in (0, 1):
            raise ValueError("Attendance is binary for one scheduled person/slot")
        return self


def _whole_hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def visible_records(records: Iterable[EventRecord], *, as_of: datetime) -> tuple[EventRecord, ...]:
    """Resolve visible versions before grouping: a newer late correction cannot enter a backtest."""
    cutoff = instant(as_of)
    history: dict[tuple[str, str, RecordTarget, str], dict[int, EventRecord]] = defaultdict(dict)
    for row in records:
        if row.available_at > cutoff:
            continue
        key = row.hospital_id, row.unit_id, row.target, row.sample_id
        prior = history[key].get(row.revision)
        if prior is not None and row != prior:
            # An identical retransmission may have a later receipt.
            if row.model_dump(exclude={"available_at"}) != prior.model_dump(
                exclude={"available_at"}
            ):
                raise ValueError(f"Conflicting event label version: {key} v{row.revision}")
            if row.available_at >= prior.available_at:
                continue
        history[key][row.revision] = row
    visible = []
    hourly_slots = set()
    for key in sorted(history):
        row = history[key][max(history[key])]
        if row.withdrawn:
            continue
        # Attendance has one exposure per scheduled person, other hourly labels one per stratum.
        if row.target in {"arrivals", "workload", "downstream", "background_workload"}:
            slot = (
                row.hospital_id,
                row.unit_id,
                row.target,
                row.context,
                row.start,
                row.background_origin,
            )
            if slot in hourly_slots:
                raise ValueError(f"Duplicate hourly exposure under different sample IDs: {slot}")
            hourly_slots.add(slot)
        visible.append(row)
    return tuple(visible)


class EventDistribution(Closed):
    """A discrete distribution with explicit unresolved right-tail probability.

    tail_after is in residual minutes since the forecast origin. It is the last
    follow-up time when a positive tail remains. No mean or extrapolation is
    reported for a censored tail. support counts contributing exposures.
    """

    status: Literal["ok", "unavailable"]
    reason: str
    stratum: Literal["unit", "unit_hour"]
    support: Annotated[StrictInt, Field(ge=0)]
    values: tuple[Nonnegative, ...] = ()
    probabilities: tuple[Annotated[Nonnegative, Field(le=1)], ...] = ()
    tail_probability: Annotated[Nonnegative, Field(le=1)] | None = None
    tail_after: Nonnegative | None = None

    @model_validator(mode="after")
    def valid_mass(self) -> Self:
        if self.status == "unavailable":
            if (
                self.values
                or self.probabilities
                or self.tail_after is not None
                or self.tail_probability is not None
            ):
                raise ValueError("An unavailable distribution cannot contain predicted mass")
            return self
        if (
            self.support == 0
            or self.tail_probability is None
            or len(self.values) != len(self.probabilities)
        ):
            raise ValueError("An available law requires observations, paired masses and a tail")
        if any(a >= b for a, b in zip(self.values, self.values[1:], strict=False)):
            raise ValueError("Outcome support must be strictly increasing")
        if not isclose(
            fsum(self.probabilities) + self.tail_probability, 1.0, rel_tol=1e-12, abs_tol=1e-12
        ):
            raise ValueError("Known and unidentified mass must sum to one")
        if (self.tail_probability > 0) != (self.tail_after is not None) or (
            self.tail_after is not None and self.values and self.tail_after < self.values[-1]
        ):
            raise ValueError("A remaining tail requires a last observed follow-up")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def mean(self) -> float | None:
        if self.status != "ok" or self.tail_probability != 0:
            return None
        return fsum(v * p for v, p in zip(self.values, self.probabilities, strict=True))

    def cdf(self, value: float) -> float | None:
        if not isfinite(value):
            raise ValueError("CDF threshold must be finite")
        if self.status != "ok" or (self.tail_after is not None and value > self.tail_after):
            return None
        return min(1.0, fsum(self.probabilities[: bisect_right(self.values, value)]))


# The index contains anonymised, sorted duration-or-amount / completion pairs.
_StratumKey = tuple[str, str, Target, str, int | None]
_Observation = tuple[float, bool]


@dataclass(frozen=True)
class EventForecastModel:
    fit_as_of: datetime
    records: tuple[EventRecord, ...]
    min_samples: int
    _index: Mapping[_StratumKey, tuple[_Observation, ...]] = field(repr=False)

    @classmethod
    def fit(cls, records: Iterable[EventRecord], *, as_of: datetime, min_samples: int = 3) -> Self:
        if type(min_samples) is not int or min_samples < 1:
            raise ValueError("min_samples must be a positive integer")
        cutoff = instant(as_of)
        rows = visible_records(records, as_of=cutoff)
        groups: dict[_StratumKey, list[_Observation]] = defaultdict(list)
        for r in rows:
            if r.target == "background_workload":
                # Network composition input; it is not an observed total workload.
                continue
            if r.target in _DURATIONS:
                value = (r.end - r.start).total_seconds() / 60
            else:
                assert r.value is not None  # validated complete hourly exposure
                value = r.value
            key = (r.hospital_id, r.unit_id, r.target, r.context)
            groups[(*key, None)].append((value, r.observed))
            groups[(*key, r.start.astimezone(_PARIS).hour)].append((value, r.observed))
        return cls(
            cutoff,
            rows,
            min_samples,
            MappingProxyType({k: tuple(sorted(v)) for k, v in groups.items()}),
        )

    def predict(
        self,
        target: Target,
        unit_id: str,
        *,
        as_of: datetime,
        at: datetime | None = None,
        started_at: datetime | None = None,
        context: str = "all",
        context_available_at: datetime | None = None,
        hospital_id: str = "local",
    ) -> EventDistribution:
        """Predict from public context. Durations assume the episode is observed still active."""
        origin = instant(as_of)
        if target not in get_args(Target):
            raise ValueError(f"Unknown forecast target: {target}")
        if self.fit_as_of > origin:
            raise ValueError("Training receipt cutoff is later than forecast origin")
        if context != "all" and context_available_at is None:
            raise ValueError("A stratifying context requires a receipt")
        if context_available_at is not None and instant(context_available_at) > origin:
            raise ValueError("Context unavailable at forecast origin")
        elapsed = 0.0
        if target in _DURATIONS:
            if started_at is None or at is not None:
                raise ValueError(
                    "Duration forecasts require the actual start of an ongoing episode"
                )
            landmark = instant(started_at)
            elapsed = (origin - landmark).total_seconds() / 60
            if elapsed < 0:
                raise ValueError("Process has not started at forecast origin")
            if context_available_at is not None and instant(context_available_at) > landmark:
                raise ValueError("Duration strata require context known at process start")
        else:
            if started_at is not None:
                raise ValueError("Hourly forecast cannot take a process start")
            landmark = instant(at) if at is not None else _whole_hour(origin)
            if at is None and landmark < origin:
                landmark += _HOUR
            if landmark < origin or landmark != _whole_hour(landmark):
                raise ValueError("Target must be a whole forecast hour starting at/after origin")
        prefix = (hospital_id, unit_id, target, context)
        support = 0
        strata: tuple[tuple[int | None, Literal["unit_hour", "unit"]], ...] = (
            (landmark.astimezone(_PARIS).hour, "unit_hour"),
            (None, "unit"),
        )
        for hour, label in strata:
            group = self._index.get((*prefix, hour), ())
            if target in _DURATIONS:
                # T > elapsed: completions/censors at or before the landmark leave the risk set.
                group = group[bisect_right(group, (elapsed, True)) :]
            support = len(group)
            if support < self.min_samples:
                continue
            if target in _DURATIONS:
                return _residual(group, elapsed, label)
            counts = Counter(v for v, _ in group)
            return EventDistribution(
                status="ok",
                reason="",
                stratum=label,
                support=support,
                values=tuple(counts),
                probabilities=tuple(n / support for n in counts.values()),
                tail_probability=0.0,
            )
        return EventDistribution(
            status="unavailable",
            reason="insufficient_at_risk" if target in _DURATIONS else "insufficient_exposures",
            stratum="unit",
            support=support,
        )


def _residual(
    group: tuple[_Observation, ...], elapsed: float, stratum: Literal["unit", "unit_hour"]
) -> EventDistribution:
    # Conditional Kaplan-Meier. At ties, failures are counted before censoring.
    at_risk = len(group)
    survival = 1.0
    times: list[float] = []
    masses: list[float] = []
    for duration, tied in groupby(group, key=lambda row: row[0]):
        outcomes = [observed for _, observed in tied]
        failures = sum(outcomes)
        if failures:
            hazard = failures / at_risk
            times.append(duration - elapsed)
            masses.append(survival * hazard)
            survival *= 1 - hazard
        at_risk -= len(outcomes)
    return EventDistribution(
        status="ok",
        reason="right_censored_tail" if survival else "",
        stratum=stratum,
        support=len(group),
        values=tuple(times),
        probabilities=tuple(masses),
        tail_probability=survival,
        tail_after=group[-1][0] - elapsed if survival else None,
    )
