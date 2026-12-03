"""Route the approved workflow to the matching synthetic desk through visible documents."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from services.cu_research.desk import Desk
from services.cu_sandbox.portal import catalog
from services.cu_sandbox.workflows import CASES, CLEANING, layout


def test_directory_is_shared_across_goals_and_contains_no_private_intent_fields() -> None:
    intent = {
        "site": "cu-demo-0",
        "action": CLEANING,
        "unit": "U1",
        "decision_sha256": "private-archive-id",
    }
    portal = catalog(intent)
    assert portal.revision == catalog(intent).revision
    assert all(
        value not in html
        for html in portal.pages.values()
        for value in (intent["site"], intent["decision_sha256"])
    )
    for action in CASES:
        other = catalog({**intent, "action": action, "unit": "U1"})
        assert other.pages == portal.pages
        assert other.revision != portal.revision
    order = catalog({**intent, "action": "dispatch_ordered_cleaning"})
    assert order.destination == portal.destination
    assert order.action_page != portal.action_page
    alternate = catalog({**intent, "site": "cu-demo-2"})
    assert alternate.pages[alternate.start] != portal.pages[portal.start]
    with pytest.raises(ValueError):
        catalog({**intent, "action": "unknown"})


@pytest.mark.skipif(os.getenv("HOSPITALOS_CU_BROWSER_TEST") != "1", reason="requires Chromium")
def test_all_operations_require_remembering_the_observed_desk() -> None:
    site = "cu-demo-2"
    portal = catalog({"site": site, "action": CLEANING, "unit": "U1"})
    with Desk(portal, os.getenv("CU_TEST_CHROMIUM")) as browser:
        for action in (*CASES, CLEANING):
            task = catalog({"site": site, "action": action, "unit": "U1"})
            browser.open(task.start)
            home = browser.observe()
            assert task.read_system(home) is None
            browser.follow(task.reference_link(home, None), home.fingerprint)
            source = browser.observe()
            assert source.title == layout(action)["title"]
            retained = task.read_system(source)
            assert retained == layout(action)["system"]
            assert task.read_system(replace(source, page=task.start)) is None
            assert task.read_system(replace(source, text=source.text + "\n" + source.text)) is None

            browser.follow(task.reference_link(source, retained), source.fingerprint)
            directory = browser.observe()
            assert source.title not in directory.text
            assert task.read_system(directory) is None
            with pytest.raises(ValueError):
                task.reference_link(directory, None)
            browser.follow(task.reference_link(directory, retained), directory.fingerprint)
            destination = browser.observe()
            assert task.verify_destination(destination, retained)
            assert not task.verify_destination(destination, None)
            assert not task.verify_destination(replace(destination, page=task.start), retained)
            missing = destination.text.replace(task.action_title, "")
            assert not task.verify_destination(replace(destination, text=missing), retained)
