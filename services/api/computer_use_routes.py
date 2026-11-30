"""Opt-in synthetic desk routes. They are absent from the default observation-only API."""

from __future__ import annotations

import html
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from services.cu_sandbox.ledger import Ledger, Refused


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class DeskWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: str = Field(pattern=r"^U[01]$")


def register_computer_use_routes(
    app: FastAPI,
    clock: Callable[[], datetime],
    database: Path,
    archive: Callable[[str], dict[str, Any] | None],
) -> None:
    ledger = Ledger(database, clock)

    def safe(call: Callable[[], Mapping[str, Any]]) -> dict[str, Any]:
        try:
            return dict(call())
        except Refused as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/hybrid/cu/exercises")
    def create_exercise() -> dict[str, str]:
        key = uuid4()
        anchor, _ = ledger.exercise(key)
        return {
            "key": str(key),
            "site": f"cu-demo-{key}",
            "anchor": anchor.isoformat(),
            "model": "Qwen/Qwen3.5-27B",
            "scope": "synthetic_desk_only",
        }

    @app.post("/hybrid/cu/exercises/{key}/publish/{forecast_id}")
    def publish(key: UUID, forecast_id: str) -> dict[str, Any]:
        issued = archive(forecast_id)
        if issued is None:
            raise HTTPException(status_code=404, detail="Unknown archived scenario")
        return safe(lambda: ledger.publish(key, issued))

    @app.get("/hybrid/cu/tasks/{forecast_id}")
    def task(forecast_id: str) -> dict[str, Any]:
        return safe(lambda: ledger.view(forecast_id))

    @app.post("/hybrid/cu/tasks/{forecast_id}/approve")
    def approve(forecast_id: str, body: Approval) -> dict[str, Any]:
        return safe(lambda: ledger.approve(forecast_id, body.digest))

    @app.get("/hybrid/cu/desk/{forecast_id}", response_class=HTMLResponse)
    def desk(forecast_id: str) -> HTMLResponse:
        nonce = secrets.token_urlsafe(24)
        episode = html.escape(forecast_id)
        page = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><title>Poste fictif bionettoyage</title>
<meta name="viewport" content="width=device-width">
<style nonce="{nonce}">body{{font:18px system-ui;max-width:720px;margin:48px auto;padding:24px}}
button{{font:inherit;padding:16px;margin:8px}}pre{{white-space:pre-wrap;background:#eef;padding:16px}}</style>
</head><body><h1>Priorité de bionettoyage</h1><p>Exercice {episode}</p>
<button data-cu-id="priority-U0" type="button">Priorité U0</button>
<button data-cu-id="priority-U1" type="button">Priorité U1</button>
<button data-cu-id="submit" type="button" disabled>Enregistrer</button>
<p data-cu-status>Choisir une unité.</p><pre data-cu-receipt hidden></pre>
<script nonce="{nonce}">
const token = new URLSearchParams(location.hash.slice(1)).get("token");
let unit = null;
for (const button of document.querySelectorAll("[data-cu-id^=priority-]")) {{
  button.addEventListener("click", () => {{
    unit = button.dataset.cuId.slice("priority-".length);
    document.querySelector("[data-cu-id=submit]").disabled = false;
    document.querySelector("[data-cu-status]").textContent = "Priorité choisie : " + unit;
  }});
}}
document.querySelector("[data-cu-id=submit]").addEventListener("click", async () => {{
  const response = await fetch("/hybrid/cu/desk/{episode}/write", {{
    method: "POST", headers: {{"Content-Type":"application/json","X-CU-Lease":token || ""}},
    body: JSON.stringify({{unit}})
  }});
  const body = await response.json();
  if (!response.ok) throw new Error(body.detail || "refus");
  const receipt = document.querySelector("[data-cu-receipt]");
  receipt.textContent = JSON.stringify(body);
  receipt.hidden = false;
  document.querySelector("[data-cu-status]").textContent = "Demande enregistrée et relue.";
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
