"""Factual observation contracts; these do not issue forecasts or update a model."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, Nonnegative, instant


class Observed(Closed):
    waiting: Annotated[int, Field(ge=0, strict=True)]
    occupied: Annotated[int, Field(ge=0, strict=True)]
    nursing_backlog_minutes: Nonnegative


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


class Truth(Closed):
    hospital_id: Identifier
    origin_at: datetime
    frames: Annotated[tuple[Followup, ...], Field(min_length=8, max_length=16)]
    # Ground truth at the decision, which can become known after issuance. Never passed to predict.
    forecast_id: Identifier | None = None
    bundle_id: Identifier | None = None
    executed_plan_id: Identifier | None = None
    origin_observation: Followup | None = None
    new_action_during_followup: bool | None = Field(strict=True)

    @field_validator("origin_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def span(self) -> Self:
        if self.bundle_id is not None and self.forecast_id is None:
            raise ValueError("A versioned outcome requires the sealed forecast_id")
        if self.origin_observation is not None and self.origin_observation.at != self.origin_at:
            raise ValueError("Independent initial observation must refer to the decision instant")
        if (
            self.executed_plan_id is not None
            and self.new_action_during_followup is not None
            and ((self.executed_plan_id != "no_op") != self.new_action_during_followup)
        ):
            raise ValueError("Executed plan conflicts with the declared exposure")
        check_grid(self.origin_at, self.frames)
        return self
