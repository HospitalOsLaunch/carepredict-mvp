"""Exercise a disposable authenticated synthetic site through the cockpit."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from services.api.site_access import Accounts
from services.site_storage import SiteStorage


def main() -> None:
    accounts = Accounts(SiteStorage.open(Path(os.environ["TEST_SITE_ROOT"]), "test-access"))
    url = os.environ["TEST_COCKPIT_URL"]
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        for login, name, role in (("alice", "Alice", "operator"), ("bob", "Bob", "reader")):
            secret = accounts.issue(login, name, role)
            try:
                context = browser.new_context(
                    http_credentials={"username": login, "password": secret}
                )
                page = context.new_page()
                page.goto(url)
                page.get_by_role("link", name="Se connecter").click()
                expect(
                    page.get_by_text("Journal partagé · test-access · " + name, exact=False)
                ).to_be_visible(timeout=20000)
                evaluate = page.get_by_role("button", name="Évaluer maintenant", exact=True)
                if role == "operator":
                    evaluate.first.click()
                    page.get_by_role("button", name="Valider", exact=True).first.click()
                    expect(
                        page.get_by_text("Validée par Alice (vous)", exact=False).first
                    ).to_be_visible()
                else:
                    expect(evaluate).to_have_count(0)
                    page.goto(url + "/#/journal")
                    expect(
                        page.get_by_role("heading", name="Journal des décisions")
                    ).to_be_visible()
                    expect(page.get_by_role("button", name="C'est fait")).to_have_count(0)
                    expect(
                        page.get_by_role("link", name="Alice", exact=False).first
                    ).to_be_visible()
                context.close()
            finally:
                accounts.path(login).unlink()
        browser.close()


if __name__ == "__main__":
    main()
