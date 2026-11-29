"""Audit endpoints enabled only on the locally configured synthetic shadow journal."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from sqlite3 import OperationalError
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query

from hospitalos.operational.contract import instant
from hospitalos.operational.observation_journal import (
    ClockRegression,
    EpisodeSummary,
    EpisodeView,
    ObservationJournal,
    Receipt,
)


def register_observation_routes(
    app: FastAPI, journal: ObservationJournal, clock: Callable[[], datetime]
) -> None:
    def cutoff(as_of: datetime | None) -> datetime:
        now = instant(clock())
        if as_of is None:
            return now
        try:
            at = instant(as_of)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if at > now:
            raise HTTPException(status_code=422, detail="Audit cutoff exceeds the server clock")
        return at

    @app.get("/hybrid/dynamics/observations", response_model=tuple[EpisodeSummary, ...])
    def list_episodes(
        as_of: datetime | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> tuple[EpisodeSummary, ...]:
        try:
            return journal.list_episodes(cutoff(as_of), limit)
        except OperationalError as error:
            raise HTTPException(
                status_code=503, detail="Observation journal temporarily unavailable"
            ) from error

    @app.get("/hybrid/dynamics/observations/{episode_id}", response_model=EpisodeView)
    def get_episode(episode_id: str, as_of: datetime | None = None) -> EpisodeView:
        try:
            return journal.view(episode_id, cutoff(as_of))
        except (ClockRegression, OperationalError) as error:
            raise HTTPException(
                status_code=503, detail="Observation journal temporarily unavailable"
            ) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Unknown episode at this time") from error

    @app.post("/hybrid/dynamics/observations/{episode_id}/receipts", response_model=EpisodeView)
    def add_receipt(episode_id: str, receipt: Receipt) -> EpisodeView:
        try:
            return journal.observe(episode_id, receipt, clock())
        except (ClockRegression, OperationalError) as error:
            raise HTTPException(
                status_code=503, detail="Observation journal temporarily unavailable"
            ) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Unknown episode at this time") from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
