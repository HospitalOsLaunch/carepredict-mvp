"""Separate Qwen 27B worker for the synthetic browser desk."""

from __future__ import annotations

import argparse
import json
import logging
import os
import urllib.request
from importlib import import_module
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlsplit

from services.cu_sandbox.controller import (
    NoRedirect,
    Planner,
    Snapshot,
    WorkerMemory,
    execute,
    planner_from_env,
)
from services.cu_sandbox.ledger import Ledger
from services.cu_sandbox.navigation import prepare as prepare_navigation
from services.cu_sandbox.replay import image_ok
from services.cu_sandbox.workflows import CASES, CLEANING, TARGETS, layout
from services.site_storage import SiteStorage

# Fail closed if the recordable DOM stops being the fixed synthetic desk.
SURFACE = """(el, spec) => {
  const c = [...el.children];
  const choices = [...spec.choices, ["submit", spec.confirm]], last = c.at(-1);
  return c.length === 3 + choices.length && c.every(x => x.childElementCount === 0)
    && c[0].matches("small") && c[0].textContent === "POSTE FICTIF · " + spec.system
    && c[1].matches("h1") && c[1].textContent === spec.title
    && choices.every(([id,text],i) => c[i+2].matches("button") &&
      c[i+2].dataset.cuId === id && c[i+2].textContent === text)
    && last.matches("p[data-cu-status]") && [spec.before, spec.after, "Revue humaine requise.",
      ...spec.choices.map(([_,s]) => "Sélection : " + s)].includes(last.textContent)
    && [...el.childNodes].every(n => n.nodeType !== 3 || !n.textContent.trim());
}"""


class PlaywrightDesk:
    def __init__(self, base_url: str, *, executable_path: str | None = None):
        self.base_url = base_url.rstrip("/")
        origin = urlsplit(self.base_url)
        if (
            origin.scheme not in {"http", "https"}
            or origin.hostname not in {"localhost", "127.0.0.1", "::1"}
            or origin.username is not None
            or origin.password is not None
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Le poste synthétique doit être une origine locale isolée.")
        self.executable_path = executable_path
        self.desk_url = ""
        self.token = ""
        self.last: Snapshot | None = None
        self.playwright: Any = None
        self.browser: Any = None
        self.page: Any = None

    def check_site(self, hospital: str) -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(self.base_url + "/hybrid/cu/site", timeout=5) as response:
            if json.loads(response.read()) != {
                "hospital_id": hospital,
                "scope": "synthetic_desk_only",
            }:
                raise ValueError("Le poste synthétique ne correspond pas à cet établissement.")

    def _bind(self, episode: str, token: str) -> None:
        self.desk_url = f"{self.base_url}/hybrid/cu/desk/{quote(episode, safe='')}"
        self.token = token

    def prepare(
        self, ledger: Ledger, episode: str, token: str, intent: dict[str, str], planner: Planner
    ) -> WorkerMemory:
        self._bind(episode, token)
        self.reference()
        return prepare_navigation(ledger, episode, token, intent, planner, self.executable_path)

    def open(self, episode: str, token: str) -> None:
        self._bind(episode, token)
        sync_playwright = import_module("playwright.sync_api").sync_playwright
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(
            headless=True,
            executable_path=self.executable_path,
        )
        self.page = self.browser.new_page(
            viewport={"width": 1024, "height": 768},
            device_scale_factor=1,
            service_workers="block",
        )
        allowed = {
            self.desk_url: "GET",
            self.desk_url + "/receipt": "GET",
            self.desk_url + "/apply": "POST",
        }

        def guarded(route: Any) -> None:
            request = route.request
            if allowed.get(request.url) != request.method:
                route.abort()
                return
            # Keep the capability outside page JS, URLs and screenshots; never forward a redirect.
            response = route.fetch(
                headers={**request.headers, "x-cu-lease": token}, max_redirects=0
            )
            try:
                if 300 <= response.status < 400:
                    route.abort()
                else:
                    route.fulfill(response=response)
            finally:
                response.dispose()

        self.page.route("**/*", guarded)
        self.page.goto(self.desk_url, wait_until="networkidle")

    def snapshot(self) -> Snapshot:
        surface = self.page.locator('main#cu-surface[data-cu-version="1"]')
        if self.page.url != self.desk_url or surface.count() != 1:
            raise RuntimeError("Surface non reconnue : aucune capture.")
        action = str(surface.get_attribute("data-workflow"))
        if action != CLEANING and action not in CASES:
            raise RuntimeError("Surface non reconnue : aucune capture.")
        if not surface.evaluate(SURFACE, layout(action)):
            raise RuntimeError("Surface non reconnue : aucune capture.")
        box = surface.bounding_box()
        if not box or not (0 < box["width"] <= 1280 and 0 < box["height"] <= 1024):
            raise RuntimeError("Dimensions du poste non reconnues.")
        controls = surface.locator("button[data-cu-id]:visible:enabled")
        points: list[tuple[str, float, float]] = []
        for i in range(controls.count()):
            button = controls.nth(i)
            name, b = button.get_attribute("data-cu-id"), button.bounding_box()
            if name not in TARGETS or b is None:
                raise RuntimeError("Contrôle non reconnu.")
            x = (b["x"] + b["width"] / 2 - box["x"]) / box["width"]
            y = (b["y"] + b["height"] / 2 - box["y"]) / box["height"]
            if not (0 <= x <= 1 and 0 <= y <= 1):
                raise RuntimeError("Contrôle hors du poste.")
            points.append((str(name), x, y))
        spec = layout(action)
        status = surface.locator("[data-cu-status]").inner_text()
        pressed = surface.locator('button[aria-pressed="true"]:visible')
        selected = None
        enabled = {point[0] for point in points}
        if status == spec["after"]:
            if enabled:
                raise RuntimeError("Le poste déjà enregistré doit être verrouillé.")
        elif status == spec["before"]:
            if pressed.count() or "submit" in enabled:
                raise RuntimeError("État initial du poste incohérent.")
        else:
            if pressed.count() != 1 or "submit" not in enabled:
                raise RuntimeError("Sélection ambiguë sur le poste.")
            selected = pressed.get_attribute("data-cu-id")
            label = dict(spec["choices"]).get(selected or "")
            if not label or selected not in enabled or status != f"Sélection : {label}":
                raise RuntimeError("La sélection et le statut du poste divergent.")
        png: bytes = surface.screenshot(type="png", animations="disabled", scale="css")
        if not image_ok(png):
            raise RuntimeError("Capture hors limites.")
        self.last = Snapshot(
            png, tuple(p[0] for p in points), tuple(points), True, action, selected=selected
        )
        return self.last

    def click(self, target: str) -> None:
        before = self.last
        now = self.snapshot()
        if not before or before != now or target not in now.controls:
            raise RuntimeError("L’écran a changé avant le clic.")
        self.page.locator(f'#cu-surface [data-cu-id="{target}"]:visible:enabled').click()

    def reference(self) -> None:
        """Outside the page: the lease never reaches page JS; a refusal raises HTTPError."""
        request = urllib.request.Request(
            self.desk_url + "/reference", headers={"X-CU-Lease": self.token}
        )
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(
            request, timeout=5
        ) as response:
            if json.loads(response.read()) != {"status": "current"}:
                raise RuntimeError("Ordre H4 non confirmé par le service de référence.")

    def receipt(self) -> dict[str, Any] | None:
        row = self.page.locator('pre[data-cu-receipt][data-ready="true"]')
        row.wait_for(state="attached", timeout=5000)
        return cast(dict[str, Any], json.loads(row.text_content()))

    def close(self) -> None:
        if self.browser is not None:
            self.browser.close()
        if self.playwright is not None:
            self.playwright.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process one approved episode")
    args = parser.parse_args()
    site = SiteStorage.optional()
    database = str(site.database("exercise-ledger")) if site else os.environ.get("HOSPITALOS_CU_DB")
    base_url = os.environ.get("HOSPITALOS_CU_BASE_URL")
    if not database or not base_url:
        raise SystemExit("Configure a site or HOSPITALOS_CU_DB, and HOSPITALOS_CU_BASE_URL")
    from datetime import UTC, datetime

    ledger = Ledger(Path(database), lambda: datetime.now(UTC))
    planner: Planner | None = None
    model_error: str | None = None
    episodes = ledger.approved()
    if not episodes:
        return
    if site is not None:
        PlaywrightDesk(base_url).check_site(site.hospital)
    for episode in episodes:
        # Receipt recovery must work even during a model outage. The atomic claim in execute
        # independently checks the current phase and disallows writing on a readback lease.
        if planner is None:
            with ledger.reader() as db:
                needs_model = ledger.order(db, episode) is None
            if needs_model:
                try:
                    planner = planner_from_env()
                except (RuntimeError, ValueError) as exc:
                    model_error = str(exc)
                    continue
        try:
            desk = PlaywrightDesk(
                base_url, executable_path=os.environ.get("HOSPITALOS_CU_CHROMIUM")
            )
            processed = execute(ledger, episode, planner, desk)
        except Exception as exc:
            # One failed desk must not starve other approved episodes. Individual outcomes persist.
            logging.getLogger(__name__).warning("Revue du poste : %s", type(exc).__name__)
            processed = True
        if args.once and processed:
            return
    if model_error:
        raise SystemExit(model_error)


if __name__ == "__main__":
    main()
