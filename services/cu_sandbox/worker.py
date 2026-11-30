"""Separate Qwen 27B worker for the synthetic browser desk."""

from __future__ import annotations

import argparse
import json
import os
from importlib import import_module
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from services.cu_sandbox.controller import Snapshot, execute, planner_from_env
from services.cu_sandbox.ledger import Ledger


class PlaywrightDesk:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.playwright: Any = None
        self.browser: Any = None
        self.page: Any = None

    def open(self, episode: str, token: str) -> None:
        sync_playwright = import_module("playwright.sync_api").sync_playwright
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=True)
        self.page = self.browser.new_page(viewport={"width": 1024, "height": 768})
        path = quote(episode, safe="")
        self.page.goto(
            f"{self.base_url}/hybrid/cu/desk/{path}#token={token}",
            wait_until="networkidle",
        )

    def snapshot(self) -> Snapshot:
        locator = self.page.locator("[data-cu-id]:visible:not([disabled])")
        controls = tuple(locator.nth(i).get_attribute("data-cu-id") for i in range(locator.count()))
        if any(control is None for control in controls):
            raise RuntimeError("Unlabelled control")
        return Snapshot(self.page.screenshot(type="png"), tuple(str(value) for value in controls))

    def click(self, target: str) -> None:
        self.page.locator(f'[data-cu-id="{target}"]:visible:not([disabled])').click()
        self.page.wait_for_timeout(100)

    def receipt(self) -> dict[str, Any] | None:
        row = self.page.locator("pre[data-cu-receipt]:visible")
        if row.count() != 1:
            return None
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
    database = os.environ.get("HOSPITALOS_CU_DB")
    base_url = os.environ.get("HOSPITALOS_CU_BASE_URL")
    if not database or not base_url:
        raise SystemExit("HOSPITALOS_CU_DB and HOSPITALOS_CU_BASE_URL are required")
    from datetime import UTC, datetime

    ledger = Ledger(Path(database), lambda: datetime.now(UTC))
    planner = planner_from_env()
    episodes = ledger.approved()
    if not episodes:
        return
    count = 1 if args.once else len(episodes)
    for episode in episodes[:count]:
        execute(ledger, episode, planner, PlaywrightDesk(base_url))


if __name__ == "__main__":
    main()
