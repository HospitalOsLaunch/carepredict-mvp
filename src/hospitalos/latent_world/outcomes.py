"""Timestamped observations shared by prospective learning and independent scoring."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator

from hospitalos.operational.contract import Closed, Identifier, instant

from .observations import Followup as Followup
from .observations import Observed as Observed
from .observations import check_grid as check_grid
from .scenario_contract import OperationalControls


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
