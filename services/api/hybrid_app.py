"""Local prototype API; no authentication, hospital connector or execution endpoint.

Loopback only. Optional live routes require an immutable shadow-mode store.
Receipt ingestion remains a trusted local adapter operation, never a public API.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import OperationalError

from fastapi import FastAPI, HTTPException, Response

from hospitalos.hybrid.live_models import LiveSnapshot, PlanningOptions, ShadowEpisode
from hospitalos.hybrid.live_store import LiveStore
from hospitalos.hybrid.planning import Plan, PlanRequest, plan
from hospitalos.operational.dynamics_service import DynamicsRequest, DynamicsResult, assess_dynamics
from hospitalos.operational.observation_journal import ClockRegression, ObservationJournal
from services.api.decision_journal import register_journal
from services.api.dynamics_observation import register_observation_routes
from services.api.latent_routes import register_latent_routes
from services.api.observation_feed import ObservationFeed
from services.api.observation_monitor import register_monitor


def create_app(
    live: LiveStore | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    *,
    observation_journal: ObservationJournal | None = None,
    observation_inbox: Path | None = None,
    close_observation_journal: bool = False,
    decision_database: Path | None = None,
    latent_database: Path | None = None,
    computer_use_database: Path | None = None,
) -> FastAPI:
    if live is not None and live.policy.mode != "shadow":
        raise ValueError("The local API only accepts a shadow-mode store")
    if observation_inbox is not None and observation_journal is None:
        raise ValueError("Observation intake needs a persistent journal")
    feed = (
        ObservationFeed(observation_inbox, observation_journal)
        if observation_inbox is not None and observation_journal is not None
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        task = asyncio.create_task(feed.run(clock, stop)) if feed is not None else None
        try:
            yield
        finally:
            stop.set()
            try:
                if task is not None:
                    await task
            finally:
                if close_observation_journal and observation_journal is not None:
                    observation_journal.close()

    app = FastAPI(
        title="HospitalOS Hybrid MVP - local prototype", version="0.2.0", lifespan=lifespan
    )
    if live is not None:
        configured = os.environ.get("HOSPITALOS_DECISION_DB")
        if decision_database is not None or configured:
            register_journal(
                app, decision_database or Path(str(configured)), live.policy.hospital_id, clock
            )
    register_latent_routes(app, clock, latent_database, computer_use_database)
    if observation_journal is not None:
        register_observation_routes(app, observation_journal, clock)
        register_monitor(app, observation_journal, clock)

    @app.post("/hybrid/plan", response_model=Plan)
    def recommend(request: PlanRequest) -> Plan:
        try:
            return plan(request)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/hybrid/dynamics/shadow", response_model=DynamicsResult)
    def dynamics(request: DynamicsRequest, response: Response) -> DynamicsResult:
        try:
            result = assess_dynamics(request)
            if observation_journal is not None:
                recorded = observation_journal.record(request, result, clock())
                response.headers["X-HospitalOS-Observation-Id"] = recorded.episode_id
            return result
        except (OperationalError, ClockRegression) as error:
            raise HTTPException(
                status_code=503, detail="Observation journal temporarily unavailable"
            ) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": "local_prototype_no_external_execution"}

    if live is not None:

        @app.get("/hybrid/live", response_model=LiveSnapshot)
        def snapshot() -> LiveSnapshot:
            assert live is not None
            try:
                return live.snapshot(clock())
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

        @app.post("/hybrid/shadow", response_model=ShadowEpisode)
        def record(options: PlanningOptions) -> ShadowEpisode:
            assert live is not None
            try:
                return live.record_shadow(clock(), options)
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

    return app


def create_observation_app() -> FastAPI:
    """ASGI factory for local synthetic observation. The default API is stateless."""
    database = os.environ.get("HOSPITALOS_OBSERVATION_DB")
    if not database or database == ":memory:":
        raise ValueError("HOSPITALOS_OBSERVATION_DB must name a persistent SQLite file")
    inbox = os.environ.get("HOSPITALOS_OBSERVATION_INBOX")
    return create_app(
        observation_journal=ObservationJournal(Path(database)),
        observation_inbox=Path(inbox) if inbox else None,
        close_observation_journal=True,
    )


def create_computer_use_app() -> FastAPI:
    """ASGI factory for the isolated synthetic desk; never use a hospital connector."""
    database = os.environ.get("HOSPITALOS_CU_DB")
    if not database or database == ":memory:":
        raise ValueError("HOSPITALOS_CU_DB must name a persistent SQLite file")
    return create_app(computer_use_database=Path(database))


app = create_app()
