"""Local inference and observation intake for the trained graph world model."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import ValidationError

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import ForecastRequest
from hospitalos.latent_world.learning import OnlineWorld, Realization
from hospitalos.latent_world.outcomes import ScenarioOutcome
from hospitalos.latent_world.scenario_archive import (
    RetryConflict,
    get_issue,
    issue,
    previous_delivery,
    receive_request,
)
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.operational.contract import instant
from services.api.computer_use_routes import register_computer_use_routes
from services.cu_sandbox.reference import SqliteReference


def register_latent_routes(
    app: FastAPI,
    clock: Callable[[], datetime],
    database: Path | None,
    computer_use_database: Path | None = None,
) -> None:
    @lru_cache(maxsize=1)
    def world() -> OnlineWorld:
        if database is None:
            configured = os.getenv("HOSPITALOS_LATENT_DB")
            root = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
            db = Path(configured) if configured else root / "hospitalos" / "latent-research.sqlite"
        else:
            db = database
        db.parent.mkdir(parents=True, exist_ok=True)
        checkpoint = Path(learning.__file__).with_name("synthetic_initial.pt")
        if not checkpoint.is_file() or not checkpoint.with_name("flow_stay_weights.json").is_file():
            raise HTTPException(
                status_code=503,
                detail=(
                    "Prepare the synthetic checkpoint locally with "
                    "python -m scripts.evaluate_latent_world --prepare-cockpit"
                ),
            )
        return OnlineWorld(db, checkpoint)

    @app.post("/hybrid/latent/forecast")
    def forecast(request: ForecastRequest) -> dict[str, Any]:
        try:
            return world().forecast(request, clock())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/hybrid/latent/scenarios")
    def scenarios(
        body: dict[str, Any],
        response: Response,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        received = instant(clock())
        # A retry gets a fresh time reference while its archived JSON remains immutable.
        response.headers["X-HospitalOS-Received-At"] = received.isoformat()
        try:
            local = world()
            if idempotency_key is not None:
                cached = previous_delivery(local, body, idempotency_key)
                if cached is not None:
                    return cached
            request, anchor = receive_request(body, received)
            return issue(local, request, body, anchor, "live", received, idempotency_key, clock)
        except RetryConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValidationError as error:
            raise HTTPException(
                status_code=422,
                detail=error.errors(include_context=False, include_input=False, include_url=False),
            ) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/hybrid/latent/scenarios/replay")
    def replay(request: ScenarioRequest) -> dict[str, Any]:
        try:
            return issue(
                world(),
                request,
                request.model_dump(
                    mode="json", exclude={"shift_plan"} if request.shift_plan is None else set()
                ),
                request.origin.at,
                "replay",
                instant(clock()),
                None,
                clock,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/hybrid/latent/scenarios/{forecast_id}")
    def read_scenario(forecast_id: str) -> dict[str, Any]:
        archived = get_issue(world(), forecast_id)
        if archived is None:
            raise HTTPException(status_code=404, detail="Unknown scenario forecast")
        return archived

    @app.get("/hybrid/latent/scenarios/{forecast_id}/outcome")
    def read_receipt(forecast_id: str) -> dict[str, Any] | None:
        return world().receipt(forecast_id)

    @app.post("/hybrid/latent/outcome")
    def receive(request: Realization | ScenarioOutcome) -> dict[str, Any]:
        try:
            return world().ingest(request, clock())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    if computer_use_database is not None:
        register_computer_use_routes(
            app,
            clock,
            computer_use_database,
            lambda forecast_id: get_issue(world(), forecast_id),
            SqliteReference(lambda: world().path),
        )
