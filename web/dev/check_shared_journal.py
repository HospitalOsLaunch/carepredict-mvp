"""Optional Playwright smoke test against a fresh local synthetic demo only."""

import os

from playwright.sync_api import expect, sync_playwright


def main() -> None:
    url = "http://localhost:5173/"
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        first = browser.new_page()
        second = browser.new_page()
        first.goto(url)
        second.goto(url + "#/journal")
        expect(second.get_by_text("Journal partagé · ch-fictif", exact=False)).to_be_visible()
        response = first.request.get(url + "api/hybrid/decisions").json()
        if response != {"hospital": "ch-fictif", "revision": 0, "records": []}:
            raise RuntimeError("Start the synthetic demo with a fresh temporary journal.")
        first.get_by_text("Évaluer maintenant", exact=True).first.click()
        first.get_by_role("button", name="Valider", exact=True).first.click(timeout=30000)
        expect(second.get_by_text("Validée, à faire", exact=True).first).to_be_visible(
            timeout=15000
        )
        second.reload()
        expect(second.get_by_text("Validée, à faire", exact=True).first).to_be_visible()
        browser.close()


if __name__ == "__main__":
    main()
