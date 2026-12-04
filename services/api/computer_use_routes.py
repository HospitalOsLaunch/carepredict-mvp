"""Opt-in synthetic desk routes. They are absent from the default observation-only API."""

from __future__ import annotations

import html
import os
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.cu_sandbox import decisions, pressure, replay
from services.cu_sandbox.ledger import Ledger, Refused
from services.cu_sandbox.reference import Reference, Unavailable
from services.cu_sandbox.workflows import CASES, CLEANING, MODEL, layout
from services.site_storage import SiteStorage

PRIVATE = {
    "Cache-Control": "private, no-store",
    "Vary": "X-CU-Viewer",
    "X-Content-Type-Options": "nosniff",
}


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class CompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Handover(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_at: datetime
    facts: pressure.Facts


class DeskWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: str = Field(pattern=r"^U[01]$")


class DeskControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(min_length=1, max_length=32)


def register_workshop_site(app: FastAPI, site: SiteStorage) -> None:
    @app.get("/hybrid/cu/site")
    def workshop_site() -> dict[str, str]:
        return {"hospital_id": site.hospital, "scope": "synthetic_desk_only"}


def create_workshop_app() -> FastAPI:
    """Local opt-in for the four synthetic jobs; no H4 archive, credentials or hospital API."""
    site = SiteStorage.optional()
    database = str(site.database("exercise-ledger")) if site else os.environ.get("HOSPITALOS_CU_DB")
    if not database:
        raise RuntimeError("HOSPITALOS_CU_DB doit désigner une base dédiée au bac à sable.")
    app = FastAPI(title="HospitalOS · Atelier synthétique")
    if site is not None:
        register_workshop_site(app, site)
    register_computer_use_routes(app, lambda: datetime.now(UTC), Path(database), lambda _: None)
    return app


def register_computer_use_routes(
    app: FastAPI,
    clock: Callable[[], datetime],
    database: Path,
    archive: Callable[[str], dict[str, Any] | None],
    reference: Reference | None = None,
) -> None:
    ledger = Ledger(database, clock, reference or Unavailable())

    def safe(call: Callable[[], Mapping[str, Any]]) -> dict[str, Any]:
        try:
            return dict(call())
        except Refused as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    def private_read(call: Callable[[], Mapping[str, Any]]) -> JSONResponse:
        try:
            return JSONResponse(dict(call()), headers=PRIVATE)
        except replay.Invisible:
            raise HTTPException(404, "Passage indisponible.", headers=PRIVATE) from None
        except Refused as exc:
            raise HTTPException(409, str(exc), headers=PRIVATE) from exc

    @app.post("/hybrid/cu/exercises")
    def create_exercise(response: Response) -> dict[str, str]:
        key = uuid4()
        viewer = secrets.token_hex(32)
        operator = secrets.token_hex(32)
        anchor, _ = ledger.exercise(key, viewer=viewer, operator=operator)
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "key": str(key),
            "viewer_token": viewer,
            "operator_token": operator,
            "site": f"cu-demo-{key}",
            "anchor": anchor.isoformat(),
            "model": MODEL,
            "scope": "synthetic_desk_only",
        }

    @app.get("/hybrid/cu/situations")
    def situations() -> list[dict[str, str]]:
        return [
            {"id": key, "title": title, "description": detail}
            for key, (title, detail) in decisions.SITUATIONS.items()
        ]

    @app.post("/hybrid/cu/exercises/{key}/situations/{situation}/compare")
    def compare(
        key: UUID,
        situation: str,
        body: CompareRequest | None = None,
        operator: str = Header(default="", alias="X-CU-Operator"),
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, key=str(key)):
            raise HTTPException(403, "Autorisation opérateur requise.")
        return safe(lambda: ledger.analyse(key, situation))

    @app.post("/hybrid/cu/exercises/{key}/context")
    def context(
        key: UUID, body: Handover, operator: str = Header(default="", alias="X-CU-Operator")
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, key=str(key)):
            raise HTTPException(403, "Autorisation opérateur requise.")
        return safe(lambda: ledger.observe_context(key, body.effective_at, body.facts))

    @app.post("/hybrid/cu/exercises/{key}/forecasts/{forecast_id}/recommend")
    def recommend(
        key: UUID,
        forecast_id: str,
        body: CompareRequest | None = None,
        operator: str = Header(default="", alias="X-CU-Operator"),
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, key=str(key)):
            raise HTTPException(403, "Autorisation opérateur requise.")
        issued = archive(forecast_id)
        if not issued or issued.get("forecast_id") != forecast_id:
            raise HTTPException(404, "Prévision H4 archivée indisponible.")
        return safe(lambda: ledger.recommend(key, issued))

    @app.post("/hybrid/cu/exercises/{key}/publish/{forecast_id}")
    def publish(
        key: UUID, forecast_id: str, operator: str = Header(default="", alias="X-CU-Operator")
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, key=str(key)):
            raise HTTPException(403, "Autorisation opérateur requise.")
        issued = archive(forecast_id)
        if issued is None:
            raise HTTPException(status_code=404, detail="Unknown archived scenario")
        return safe(lambda: ledger.publish(key, issued))

    @app.get("/hybrid/cu/tasks/{forecast_id}")
    def task(
        forecast_id: str, viewer: str = Header(default="", alias="X-CU-Viewer")
    ) -> JSONResponse:
        return private_read(lambda: ledger.view(forecast_id, viewer=viewer))

    @app.get("/hybrid/cu/tasks/{forecast_id}/comparison-check")
    def check_comparison(
        forecast_id: str, viewer: str = Header(default="", alias="X-CU-Viewer")
    ) -> JSONResponse:
        return private_read(lambda: ledger.replay_comparison(forecast_id, archive, viewer=viewer))

    @app.post("/hybrid/cu/tasks/{forecast_id}/approve")
    def approve(
        forecast_id: str, body: Approval, operator: str = Header(default="", alias="X-CU-Operator")
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, episode=forecast_id):
            raise HTTPException(403, "Autorisation opérateur requise.")
        return safe(lambda: ledger.approve(forecast_id, body.digest))

    @app.post("/hybrid/cu/tasks/{forecast_id}/resume-readback")
    def resume_readback(
        forecast_id: str, body: Approval, operator: str = Header(default="", alias="X-CU-Operator")
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, episode=forecast_id):
            raise HTTPException(403, "Autorisation opérateur requise.")
        return safe(lambda: ledger.resume_readback(forecast_id, body.digest))

    @app.post("/hybrid/cu/tasks/{forecast_id}/close-uncertain")
    def close_uncertain(
        forecast_id: str, body: Approval, operator: str = Header(default="", alias="X-CU-Operator")
    ) -> dict[str, Any]:
        if not ledger.operator_ok(operator, episode=forecast_id):
            raise HTTPException(403, "Autorisation opérateur requise.")
        return safe(lambda: ledger.close_uncertain(forecast_id, body.digest))

    @app.get("/hybrid/cu/tasks/{forecast_id}/replay")
    def playback(
        forecast_id: str,
        after: int = Query(default=0, ge=0, le=2**53 - 1),
        viewer: str = Header(default="", alias="X-CU-Viewer"),
    ) -> JSONResponse:
        try:
            with ledger.reader() as db:
                body = replay.feed(db, forecast_id, viewer, clock(), after)
        except replay.Invisible:
            raise HTTPException(404, "Passage indisponible.", headers=PRIVATE) from None
        return JSONResponse(body, headers=PRIVATE)

    @app.get("/hybrid/cu/tasks/{forecast_id}/replay/frames/{seq}")
    def playback_frame(
        forecast_id: str, seq: int, viewer: str = Header(default="", alias="X-CU-Viewer")
    ) -> Response:
        try:
            with ledger.reader() as db:
                png = replay.frame(db, forecast_id, viewer, clock(), seq)
        except replay.Invisible:
            raise HTTPException(404, "Passage indisponible.", headers=PRIVATE) from None
        return Response(png, media_type="image/png", headers=PRIVATE)

    @app.get("/hybrid/cu/desk/{forecast_id}", response_class=HTMLResponse)
    def desk(forecast_id: str, lease: str = Header(default="", alias="X-CU-Lease")) -> HTMLResponse:
        nonce = secrets.token_urlsafe(24)
        try:
            intent, _ = ledger.assignment(forecast_id, lease)
        except Refused:
            raise HTTPException(
                404, "Poste indisponible.", headers={"Cache-Control": "no-store"}
            ) from None
        action = intent["action"]
        if action != CLEANING and action not in CASES:
            raise HTTPException(404, "Poste indisponible.")
        desk_layout = layout(action)
        choices = "".join(
            f'<button data-cu-id="{control}" type="button" disabled>{html.escape(label)}</button>'
            for control, label in desk_layout["choices"]
        )
        page = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><title>Poste fictif HospitalOS</title>
<meta name="viewport" content="width=device-width">
<style nonce="{nonce}">body{{font:18px system-ui;background:#e8eeed;color:#173b36;margin:0}}
main{{box-sizing:border-box;width:720px;padding:32px;background:#fff;margin:32px}}
button{{font:inherit;padding:12px 18px;margin:4px}}
button[aria-pressed=true]{{outline:3px solid #176a59}}
small{{font-weight:650;color:#386357}}[data-cu-status]{{margin-bottom:0}}</style>
</head><body><main id="cu-surface" data-cu-version="1" data-workflow="{action}">
<small>POSTE FICTIF · {html.escape(desk_layout["system"])}</small>
<h1>{html.escape(desk_layout["title"])}</h1>{choices}
<button data-cu-id="submit" type="button" disabled>{html.escape(desk_layout["confirm"])}</button>
<p data-cu-status
data-after="{html.escape(desk_layout["after"])}">{html.escape(desk_layout["before"])}</p>
</main><pre data-cu-receipt hidden></pre>
<script nonce="{nonce}">
const status = document.querySelector("[data-cu-status]");
const buttons = [...document.querySelectorAll("[data-cu-id]")];
function lock() {{ buttons.forEach(b => {{ b.disabled = true; }}); }}
async function refreshReceipt() {{
  const res = await fetch(location.pathname + "/receipt", {{cache:"no-store"}});
  if (!res.ok) throw new Error("Lecture refusée");
  const body = await res.json();
  if (body === null) return false;
  const receipt = document.querySelector("[data-cu-receipt]");
  receipt.textContent = JSON.stringify(body);
  receipt.dataset.ready = "true";
  status.textContent = status.dataset.after;
  lock();
  return true;
}}
function refused() {{ lock(); status.textContent = "Revue humaine requise."; }}
lock();
refreshReceipt().then(exists => {{
  if (!exists) buttons.filter(b => b.dataset.cuId !== "submit").forEach(b => b.disabled = false);
}}).catch(refused);
let selection = null;
for (const button of buttons.filter(b => b.dataset.cuId !== "submit")) {{
  button.addEventListener("click", () => {{
    selection = button.dataset.cuId;
    for (const b of buttons.filter(b => b.dataset.cuId !== "submit"))
      b.setAttribute("aria-pressed", String(b === button));
    document.querySelector("[data-cu-id=submit]").disabled = false;
    status.textContent = "Sélection : " + button.textContent;
  }});
}}
document.querySelector("[data-cu-id=submit]").addEventListener("click", async () => {{
  lock();
  try {{
    const response = await fetch(location.pathname + "/apply", {{
      method: "POST", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify({{target:selection}})
    }});
    if (!response.ok || !(await refreshReceipt())) refused();
  }} catch {{ refused(); }}
}});
</script></body></html>"""
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'nonce-" + nonce + "'; "
                    "script-src 'nonce-" + nonce + "'; connect-src 'self'"
                ),
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
            },
        )

    @app.get("/hybrid/cu/desk/{forecast_id}/reference")
    def reference_check(
        forecast_id: str, x_cu_lease: str = Header(alias="X-CU-Lease")
    ) -> dict[str, str]:
        return safe(lambda: ledger.reference_check(forecast_id, x_cu_lease))

    @app.post("/hybrid/cu/desk/{forecast_id}/apply")
    def apply_control(
        forecast_id: str, body: DeskControl, x_cu_lease: str = Header(alias="X-CU-Lease")
    ) -> dict[str, str]:
        return safe(lambda: ledger.apply(forecast_id, x_cu_lease, body.target))

    @app.post("/hybrid/cu/desk/{forecast_id}/write")
    def write(
        forecast_id: str,
        body: DeskWrite,
        x_cu_lease: str = Header(alias="X-CU-Lease"),
    ) -> dict[str, str]:
        return safe(lambda: ledger.desk_write(forecast_id, x_cu_lease, body.unit))

    @app.get("/hybrid/cu/desk/{forecast_id}/receipt")
    def readback(
        forecast_id: str,
        x_cu_lease: str = Header(alias="X-CU-Lease"),
    ) -> dict[str, str] | None:
        try:
            return ledger.readback(forecast_id, x_cu_lease)
        except Refused as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
