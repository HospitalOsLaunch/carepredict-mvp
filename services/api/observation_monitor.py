"""Read-only cockpit view. Alternatives and unobserved potential outcomes stay in the audit API."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query

from hospitalos.operational.contract import Closed
from hospitalos.operational.observation_journal import ObservationJournal


class OriginSummary(Closed):
    episode_id: str
    hospital_id: str
    as_of: datetime
    recorded_at: datetime
    mode: str
    receipt_count: int


class FactualError(Closed):
    query_id: str
    window_start: datetime | None
    window_end: datetime | None
    process_start: datetime | None = None
    skill: str | None = None
    target: str
    unit_id: str | None
    status: str
    absolute_error: float | None = None
    brier_score: float | None = None


def register_monitor(
    app: FastAPI, journal: ObservationJournal, clock: Callable[[], datetime]
) -> None:
    @app.get("/hybrid/dynamics/monitor", response_model=tuple[OriginSummary, ...])
    def summary(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> tuple[OriginSummary, ...]:
        return tuple(
            OriginSummary(
                episode_id=row.episode_id,
                hospital_id=row.hospital_id,
                as_of=row.as_of,
                recorded_at=row.recorded_at,
                mode=row.mode,
                receipt_count=row.receipt_count,
            )
            for row in journal.list_episodes(clock(), limit=limit)
        )

    @app.get("/hybrid/dynamics/monitor/{episode_id}", response_model=tuple[FactualError, ...])
    def scores(episode_id: str) -> tuple[FactualError, ...]:
        try:
            view = journal.view(episode_id, clock())
        except KeyError as err:
            raise HTTPException(status_code=404, detail="Unknown observation episode") from err
        queries = {entry.query_id: entry for entry in view.episode.forecasts}
        rows = []
        for score in view.forecasts:
            entry = queries[score.query_id]
            rows.append(
                FactualError(
                    query_id=score.query_id,
                    target=score.target,
                    unit_id=score.unit_id,
                    window_start=entry.window_start,
                    process_start=entry.process_start,
                    window_end=entry.window_start + timedelta(hours=1)
                    if entry.process_start is None
                    else None,
                    skill=entry.query.context if entry.query.context in ("IDE", "AS") else None,
                    status=score.status,
                    absolute_error=score.absolute_error if score.status == "scored" else None,
                    brier_score=score.brier_score if score.status == "scored" else None,
                )
            )
        net = view.network
        rows.append(
            FactualError(
                query_id="network",
                target="network_deficit",
                unit_id=None,
                window_start=net.window_start,
                window_end=net.window_end,
                status=net.status,
                absolute_error=net.absolute_error if net.status == "scored" else None,
            )
        )
        return tuple(rows)
