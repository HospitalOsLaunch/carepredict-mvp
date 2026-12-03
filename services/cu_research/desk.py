"""Offline Chromium desk. Its only action is following a visible link to a fixture document."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from importlib import import_module
from types import TracebackType
from typing import Any, Protocol

from services.cu_sandbox.decisions import digest
from services.cu_sandbox.replay import image_ok

# This name is never resolved. The context fulfills known documents directly from memory.
ORIGIN = "https://cu-research.invalid"
POLICY = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors 'none'"
)


@dataclass(frozen=True)
class Observation:
    page: str
    title: str
    text: str
    links: tuple[str, ...]
    fingerprint: str
    png: bytes


class Documents(Protocol):
    @property
    def pages(self) -> Mapping[str, str]: ...


class Desk:
    def __init__(self, case: Documents, executable_path: str | None = None):
        self._pages = dict(case.pages)
        if not self._pages or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", k) for k in self._pages):
            raise ValueError("Clé d’écran fictif invalide.")
        self._urls = {f"{ORIGIN}/{key}": key for key in self._pages}
        self._executable_path = executable_path
        self._resources = ExitStack()
        self._page: Any = None

    def __enter__(self) -> Desk:
        try:
            sync_playwright = import_module("playwright.sync_api").sync_playwright
            driver = self._resources.enter_context(sync_playwright())
            browser = driver.chromium.launch(headless=True, executable_path=self._executable_path)
            self._resources.callback(browser.close)
            context = browser.new_context(
                java_script_enabled=False,
                offline=True,
                service_workers="block",
                accept_downloads=False,
                viewport={"width": 960, "height": 720},
                device_scale_factor=1,
            )
            self._resources.callback(context.close)
            self._page = context.new_page()
            self._page.set_default_timeout(5000)
            context.route("**/*", self._serve_document)
            return self
        except BaseException:
            self._resources.close()
            raise

    def __exit__(
        self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._resources.close()
        self._page = None

    def _serve_document(self, route: Any) -> None:
        req = route.request
        key = self._urls.get(req.url)
        if (
            key is None
            or req.method != "GET"
            or req.resource_type != "document"
            or req.frame != self._page.main_frame
        ):
            route.abort()
            return
        route.fulfill(
            status=200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Content-Security-Policy": POLICY,
                "Cache-Control": "no-store",
            },
            body=self._pages[key],
        )

    def open(self, page_key: str) -> None:
        # Only for restoring a trusted journal checkpoint or opening the fixture's starting page.
        if page_key not in self._pages:
            raise ValueError("Écran absent du poste fictif.")
        self._page.goto(f"{ORIGIN}/{page_key}", wait_until="load")

    def _read(self) -> tuple[Observation, dict[str, tuple[int, str]]]:
        key = self._urls.get(self._page.url)
        if key is None or len(self._page.frames) != 1:
            raise ValueError("Document hors du poste fictif.")
        surface = self._page.locator("main:visible")
        if surface.count() != 1:
            raise ValueError("Zone de consultation ambiguë.")
        heading = surface.locator("h1:visible")
        box = surface.bounding_box()
        if (
            heading.count() != 1
            or not box
            or not (0 < box["width"] <= 1280 and 0 < box["height"] <= 1024)
        ):
            raise ValueError("Zone de consultation illisible.")
        anchors = surface.locator("a[href]:visible")
        links: dict[str, tuple[int, str]] = {}
        for i in range(anchors.count()):
            a = anchors.nth(i)
            # Root-relative exact fixture keys only. Omit external links, downloads and new tabs.
            href = a.get_attribute("href") or ""
            target = self._urls.get(ORIGIN + href)
            if (
                target is None
                or not a.is_enabled()
                or a.evaluate("link => Boolean(link.closest('[inert]'))")
                or a.get_attribute("target") not in (None, "", "_self")
                or a.get_attribute("download") is not None
            ):
                continue
            label = a.inner_text().strip()
            if not label or label in links:
                raise ValueError("Lien de consultation ambigu.")
            links[label] = (i, target)
        png: bytes = surface.screenshot(type="png", animations="disabled", scale="css")
        if not image_ok(png):
            raise ValueError("Capture fictive hors limites.")
        title, text = heading.inner_text(), surface.inner_text()
        seal = digest([key, title, text, links, hashlib.sha256(png).hexdigest()])
        return Observation(key, title, text, tuple(links), seal, png), links

    def observe(self) -> Observation:
        return self._read()[0]

    def follow(self, label: str, fingerprint: str) -> None:
        observed, links = self._read()
        if observed.fingerprint != fingerprint or label not in links:
            raise ValueError("Le lien proposé ne correspond pas à l’écran observé.")
        index, dest = links[label]
        # Playwright's actionability wait can also expire for a visible but covered link.
        # A disconnected/crashed browser raises a separate Playwright error and stays resumable.
        timeout_error = import_module("playwright.sync_api").TimeoutError
        try:
            self._page.locator("main:visible a[href]:visible").nth(index).click()
        except timeout_error:
            raise ValueError("Le lien de consultation ne peut pas être activé.") from None
        if self._urls.get(self._page.url) != dest:
            raise ValueError("La navigation n’a pas atteint le document attendu.")
