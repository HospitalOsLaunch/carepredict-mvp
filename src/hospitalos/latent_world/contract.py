"""Time-aware public origin and continuous planned staffing exposures."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Self

import numpy as np
import torch
from pydantic import Field, field_validator, model_validator
from torch import Tensor

from hospitalos.operational.contract import Closed, Identifier, instant

from .model import HISTORY, UNITS

Positive = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Nonneg = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
Minute = Annotated[float, Field(strict=True, ge=0, le=480, allow_inf_nan=False)]
Control = Annotated[float, Field(strict=True, gt=0, le=1, allow_inf_nan=False)]


class Ward(Closed):
    id: Identifier
    beds: Annotated[int, Field(strict=True, gt=0, le=2000)]
    nurses: Annotated[Positive, Field(le=1000)]
    arrivals_per_hour: Annotated[Nonneg, Field(le=1000)]


class Edge(Closed):
    source: Identifier
    target: Identifier
    weight: Annotated[Positive, Field(le=1)]


class Move(Closed):
    source: Identifier
    target: Identifier
    start_min: Minute
    end_min: Minute
    fte: Control

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.source == self.target or self.end_min <= self.start_min:
            raise ValueError("A loan needs distinct wards and a positive duration")
        return self


class Commitment(Move):
    commitment_id: Identifier
    available_at: datetime
    # Absolute anchor for offsets carried across successive physical snapshots.
    reference_at: datetime | None = None

    @field_validator("reference_at")
    @classmethod
    def anchor(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    @field_validator("available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Reading(Closed):
    waiting: Nonneg
    occupied: Nonneg
    nursing_backlog_minutes: Nonneg
    arrivals: Nonneg
    staffing_delta: Annotated[float, Field(strict=True, allow_inf_nan=False)]


class Frame(Closed):
    at: datetime
    available_at: datetime
    wards: dict[Identifier, Reading]

    @field_validator("at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Origin(Closed):
    hospital_id: Identifier
    at: datetime
    configuration_available_at: datetime
    wards: Annotated[tuple[Ward, ...], Field(min_length=2, max_length=32)]
    edges: Annotated[tuple[Edge, ...], Field(max_length=992)]
    history: Annotated[tuple[Frame, ...], Field(min_length=HISTORY, max_length=HISTORY)]
    commitments: Annotated[tuple[Commitment, ...], Field(max_length=32)] = ()

    @field_validator("at", "configuration_available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @property
    def observed_at(self) -> datetime:
        return self.history[-1].at

    @property
    def lag_minutes(self) -> float:
        return (self.at - self.observed_at).total_seconds() / 60

    def inherited_windows(self) -> list[tuple[str, str, float, float, float]]:
        """Physical minutes from the last measured census. An unanchored legacy record
        belongs to that census. Use reference_at when carrying it to a different census.
        """
        windows = []
        for m in self.commitments:
            anchor = m.reference_at or self.observed_at
            offset = (anchor - self.observed_at).total_seconds() / 60
            windows.append((m.source, m.target, offset + m.start_min, offset + m.end_min, m.fte))
        return windows

    def decision_commitments(self, horizon_minutes: float = 240.0) -> tuple[Move, ...]:
        moves = []
        for source, target, start, end, fte in self.inherited_windows():
            lo = max(0.0, start - self.lag_minutes)
            hi = min(horizon_minutes, end - self.lag_minutes)
            if hi > lo:
                moves.append(Move(source=source, target=target, start_min=lo, end_min=hi, fte=fte))
        return tuple(moves)

    @model_validator(mode="after")
    def observed(self) -> Self:
        if self.configuration_available_at > self.at or any(
            c.available_at > self.at for c in self.commitments
        ):
            raise ValueError("Ward configuration and inherited allocations must be known at origin")
        if len({c.commitment_id for c in self.commitments}) != len(self.commitments):
            raise ValueError("Duplicate inherited allocation")
        ids = {w.id for w in self.wards}
        if len(ids) != len(self.wards):
            raise ValueError("Duplicate ward")
        links = {(e.source, e.target) for e in self.edges}
        if len(links) != len(self.edges) or any(a == b or {a, b} - ids for a, b in links):
            raise ValueError("Invalid or duplicate graph edge")
        for i, frame in enumerate(self.history):
            expected = self.observed_at - timedelta(minutes=30 * (HISTORY - 1 - i))
            if (
                frame.at != expected
                or not frame.at <= frame.available_at <= self.at
                or set(frame.wards) != ids
            ):
                raise ValueError("History requires consecutive half-hours, received by this origin")
            if any(
                frame.wards[w.id].occupied > w.beds or frame.wards[w.id].staffing_delta < -w.nurses
                for w in self.wards
            ):
                raise ValueError("Public observation outside supported physical domain")
        # Validate identity and overbooking on absolute time, including in the elapsed interval.
        windows = self.inherited_windows()
        self.check_windows(windows)
        return self

    def check_moves(self, moves: tuple[Move, ...]) -> None:
        self.check_windows([(m.source, m.target, m.start_min, m.end_min, m.fte) for m in moves])

    def check_windows(self, windows: list[tuple[str, str, float, float, float]]) -> None:
        nurses = {w.id: w.nurses for w in self.wards}
        edges = {(e.source, e.target) for e in self.edges}
        if any((source, target) not in edges for source, target, *_ in windows):
            raise ValueError("Loan outside the declared links")
        for t in {start for _, _, start, _, _ in windows}:
            for uid, amount in nurses.items():
                if (
                    sum(fte for src, _, lo, hi, fte in windows if src == uid and lo <= t < hi)
                    > amount + 1e-9
                ):
                    raise ValueError("Overlapping loans exceed the donor roster")


class ForecastRequest(Closed):
    origin: Origin
    action: Annotated[tuple[Move, ...], Field(max_length=32)] = ()

    @model_validator(mode="after")
    def feasible(self) -> Self:
        if self.origin.lag_minutes:
            raise ValueError("Delayed origins require the scenario engine with census propagation")
        if any(m.end_min > 240 for m in self.action):
            raise ValueError("The direct forecast accepts actions within four hours")
        self.origin.check_moves(self.origin.decision_commitments() + self.action)
        return self


def tensors(req: ForecastRequest) -> tuple[tuple[Tensor, ...], tuple[int, ...]]:
    return path_tensors(req.origin, req.action, tuple(float(t) for t in range(30, 241, 30)))


def path_tensors(
    o: Origin, moves: tuple[Move, ...], endpoints: tuple[float, ...]
) -> tuple[tuple[Tensor, ...], tuple[int, ...]]:
    """Integrate the graph from measurement; all endpoints are physical elapsed minutes."""
    ids = {w.id: i for i, w in enumerate(o.wards)}
    beds = np.array([w.beds for w in o.wards])
    static = [[w.beds / 20, w.nurses * 4 / w.beds, w.arrivals_per_hour / w.beds] for w in o.wards]
    graph = np.zeros((len(ids), len(ids)))
    for e in o.edges:
        graph[ids[e.target], ids[e.source]] = e.weight
    h = []
    for f in o.history:
        h.append(
            [
                [
                    r.waiting / w.beds,
                    r.occupied / w.beds,
                    r.nursing_backlog_minutes / (30 * w.beds),
                    r.arrivals / w.beds,
                    r.staffing_delta * 4 / w.beds,
                ]
                for w in o.wards
                for r in [f.wards[w.id]]
            ]
        )
    inherited = o.inherited_windows()
    lag = o.lag_minutes
    proposed = [(m.source, m.target, lag + m.start_min, lag + m.end_min, m.fte) for m in moves]
    end = endpoints[-1]
    # Restart the integration grid at decision time. Neither its boundaries nor a
    # new action can split an integration step that precedes the decision.
    cuts = sorted(
        {
            0.0,
            *endpoints,
            *np.arange(0.0, lag, 15.0),
            *np.arange(lag, end, 15.0),
            *(t for _, _, lo, hi, _ in inherited + proposed for t in (lo, hi) if 0 < t < end),
        }
    )

    def controls(windows: list[tuple[str, str, float, float, float]]) -> np.ndarray:
        a = np.zeros((len(cuts) - 1, len(ids)))
        for source, target, lo, hi, fte in windows:
            active = (np.asarray(cuts[:-1]) >= lo) & (np.asarray(cuts[:-1]) < hi)
            a[active, ids[source]] -= fte
            a[active, ids[target]] += fte
        return np.asarray(a * 4 / beds, dtype=np.float64)

    values = (h, static, graph, controls(inherited), controls(proposed), np.diff(cuts) / 60)
    output_at = set(endpoints)
    return tuple(
        torch.tensor(np.asarray(v), dtype=torch.float32).unsqueeze(0) for v in values
    ), tuple(i for i, t in enumerate(cuts[1:]) if t in output_at)


def physical(values: Tensor, beds: Tensor) -> Tensor:
    return values * beds[:, None, :, None] * values.new_tensor(UNITS)
