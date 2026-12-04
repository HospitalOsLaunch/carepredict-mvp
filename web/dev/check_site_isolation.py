"""Two synthetic sites sharing local patient/unit IDs, on separate cockpit origins."""

import os

from playwright.sync_api import expect, sync_playwright


def main() -> None:
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        context = browser.new_context()
        first, second = context.new_page(), context.new_page()
        for page, port, site in ((first, 5173, "demo-a"), (second, 5174, "demo-b")):
            page.goto(f"http://localhost:{port}/")
            expect(page.get_by_text(f"Journal partagé · {site}", exact=False)).to_be_visible(
                timeout=15000
            )
            initial = page.request.get(f"http://localhost:{port}/api/hybrid/decisions").json()
            if initial != {"hospital": site, "revision": 0, "records": []}:
                raise RuntimeError("Use fresh synthetic sites only")
            page.get_by_text("Évaluer maintenant", exact=True).first.click()
            expect(page.get_by_role("button", name="Valider", exact=True).first).to_be_enabled(
                timeout=30000
            )
            expect(
                page.get_by_text("Demander le transport de P-0412", exact=True).first
            ).to_be_visible()
        first.get_by_role("button", name="Valider", exact=True).first.click()
        expect(first.get_by_text("Validée par Vous", exact=False).first).to_be_visible()
        for page, port, expected in ((first, 5173, "validated"), (second, 5174, "proposed")):
            page.goto(f"http://localhost:{port}/#/journal")
            page.reload()
            expect(page.get_by_role("heading", name="Journal des décisions")).to_be_visible()
            data = page.request.get(f"http://localhost:{port}/api/hybrid/decisions").json()
            assert len(data["records"]) == 1
            assert data["records"][0]["events"][-1]["type"] == expected
        browser.close()


if __name__ == "__main__":
    main()
