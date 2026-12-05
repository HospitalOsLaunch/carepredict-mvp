"""Local inference and observation intake for the trained graph world model."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import ValidationError

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import ForecastRequest
from hospitalos.latent_world.guard_archive import comparison, recent
from hospitalos.latent_world.learning import (
    OnlineWorld,
    Realization,
    WorldArchive,
)
from hospitalos.latent_world.model import ModelUnavailable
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


@contextmanager
def model_errors() -> Iterator[None]:
    try:
        yield
    except RetryConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValidationError as error:
        raise HTTPException(
            422, error.errors(include_context=False, include_input=False, include_url=False)
        ) from error
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise HTTPException(
                503, "Registre H4 occupé. Réessayez le même envoi.", headers={"Retry-After": "1"}
            ) from error
        raise HTTPException(
            503, "Registre H4 indisponible. Vérifiez le stockage du site."
        ) from error
    except (ModelUnavailable, OSError, json.JSONDecodeError, UnicodeError) as error:
        raise HTTPException(
            503, "World Model indisponible. Vérifiez les fichiers du modèle et le registre du site."
        ) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


def register_latent_routes(
    app: FastAPI,
    clock: Callable[[], datetime],
    database: Path | None,
    computer_use_database: Path | None = None,
    hospital: str | None = None,
) -> None:
    configured = os.getenv("HOSPITALOS_LATENT_DB")
    root = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    db = database or (
        Path(configured) if configured else root / "hospitalos" / "latent-research.sqlite"
    )
    archive = WorldArchive(db)

    @lru_cache(maxsize=1)
    def world() -> OnlineWorld:
        db.parent.mkdir(parents=True, exist_ok=True)
        checkpoint = Path(learning.__file__).with_name("synthetic_initial.pt")
        if not checkpoint.is_file() or not checkpoint.with_name("flow_stay_weights.json").is_file():
            raise ModelUnavailable("Missing model files")
        return OnlineWorld(db, checkpoint, timeout=3)

    def operational_archive(forecast_id: str) -> dict[str, Any] | None:
        # Keep the operational publication path dependent on the configured model.
        with model_errors():
            return get_issue(world(), forecast_id)

    @app.post("/hybrid/latent/forecast")
    def forecast(request: ForecastRequest) -> dict[str, Any]:
        with model_errors():
            return world().forecast(request, clock())

    @app.post("/hybrid/latent/scenarios")
    def scenarios(
        body: dict[str, Any],
        response: Response,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        received = instant(clock())
        # A retry gets a fresh time reference while its archived JSON remains immutable.
        response.headers["X-HospitalOS-Received-At"] = received.isoformat()
        with model_errors():
            response.headers["Cache-Control"] = "no-store"
            if idempotency_key is not None:
                cached = previous_delivery(archive, body, idempotency_key)
                if cached is not None:
                    return cached
            request, anchor = receive_request(body, received)
            return issue(world(), request, body, anchor, "live", received, idempotency_key, clock)

    @app.post("/hybrid/latent/scenarios/replay")
    def replay(request: ScenarioRequest) -> dict[str, Any]:
        with model_errors():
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

    @app.get("/hybrid/latent/comparisons")
    def recent_guards(response: Response) -> list[dict[str, Any]]:
        response.headers["Cache-Control"] = "no-store"
        with model_errors():
            return recent(archive, hospital) if hospital else []

    comparison_slots = BoundedSemaphore(2)

    @app.get("/hybrid/latent/comparisons/{forecast_id}")
    def compare_guard(
        forecast_id: str,
        response: Response,
        follow: bool = False,
        known: str | None = None,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if not comparison_slots.acquire(blocking=False):
            raise HTTPException(
                503, "Comparaisons en cours. Réessayez.", headers={"Retry-After": "5"}
            )
        try:
            with model_errors():
                data = comparison(
                    archive, forecast_id, follow=follow, known=known, hospital=hospital
                )
        finally:
            comparison_slots.release()
        if data is None:
            raise HTTPException(status_code=404, detail="Prévision introuvable.")
        return data

    @app.get("/hybrid/latent/scenarios/{forecast_id}")
    def read_scenario(forecast_id: str) -> dict[str, Any]:
        with model_errors():
            archived = get_issue(archive, forecast_id) if db.exists() else None
        if archived is None:
            raise HTTPException(status_code=404, detail="Unknown scenario forecast")
        return archived

    @app.get("/hybrid/latent/scenarios/{forecast_id}/outcome")
    def read_receipt(forecast_id: str) -> dict[str, Any] | None:
        with model_errors():
            return archive.receipt(forecast_id) if db.exists() else None

    @app.post("/hybrid/latent/outcome")
    def receive(request: Realization | ScenarioOutcome) -> dict[str, Any]:
        with model_errors():
            return world().ingest(request, clock())

    if computer_use_database is not None:
        register_computer_use_routes(
            app,
            clock,
            computer_use_database,
            operational_archive,
            SqliteReference(lambda: world().path),
        )
