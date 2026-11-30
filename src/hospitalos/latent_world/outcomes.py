"""Timestamped observations shared by prospective learning and independent scoring."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .contract import Nonneg
from .scenario_contract import OperationalControls


class Observed(Closed):
    waiting: Annotated[int, Field(ge=0, strict=True)]
    occupied: Annotated[int, Field(ge=0, strict=True)]
    nursing_backlog_minutes: Nonneg


class Followup(Closed):
    at: datetime
    available_at: datetime
    wards: dict[Identifier, Observed]

    @field_validator("at", "available_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def received(self) -> Self:
        if self.available_at < self.at:
            raise ValueError("Outcome received before its observation")
        return self


def check_grid(origin: datetime, frames: tuple[Followup, ...]) -> None:
    if len(frames) not in (8, 16) or any(
        frame.at != origin + timedelta(minutes=30 * i) for i, frame in enumerate(frames, 1)
    ):
        raise ValueError("Require a complete grid of eight or sixteen half-hour observations")


class ScenarioOutcome(Closed):
    forecast_id: Identifier
    bundle_id: Identifier | None = None
    hospital_id: Identifier
    executed_plan_id: Identifier | None = None
    executed_exposure: OperationalControls | None = None
    frames: Annotated[tuple[Followup, ...], Field(min_length=8, max_length=16)]
    available_at: datetime

    @field_validator("available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def availability(self) -> Self:
        if (self.executed_plan_id is None) == (self.executed_exposure is None):
            raise ValueError("Specify the executed plan or the observed controls exactly once")
        if any(f.available_at > self.available_at for f in self.frames):
            raise ValueError("Execution receipt precedes an observed result")
        return self
