"""Browser boundary of the read-only laboratory, independent from the sandbox write worker."""

from __future__ import annotations

import os
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import pytest

from services.cu_research.desk import Desk
from services.cu_research.fixtures import Case, build_case
from services.cu_research.journal import Journal
from services.cu_research.runner import run, start

browser = pytest.mark.skipif(
    not os.environ.get("HOSPITALOS_CU_BROWSER_TEST"), reason="requires Playwright and Chromium"
)


@browser
def test_only_registered_visible_same_window_document_links_can_be_followed() -> None:
    case = build_case("table", 17)
    pages = dict(case.pages)
    extra_controls = f"""
    <a href="/apply">Publier la mission</a>
    <a href="https://elsewhere.invalid/">Externe</a>
    <a href="/{case.proof_page}" target="_blank">Nouvel onglet</a>
    <a href="/{case.proof_page}" download>Télécharger</a>
    <a href="/{case.proof_page}" hidden>Invisible</a>
    <a href="/{case.proof_page}" aria-disabled="true">Indisponible</a>
    <div inert><a href="/{case.proof_page}">Zone désactivée</a></div>
    <button>Écrire</button>"""
    # Put excluded links before the accepted ones to exercise the DOM index used by follow.
    pages[case.start] = pages[case.start].replace("</h1>", "</h1>" + extra_controls)
    modified = replace(case, pages=pages)
    with Desk(modified, os.environ.get("CU_TEST_CHROMIUM")) as desk:
        with pytest.raises(ValueError):
            desk.observe()  # about:blank has no capture capability.
        with pytest.raises(ValueError):
            desk.open("https://elsewhere.invalid/")
        desk.open(case.start)
        before = desk.observe()
        permitted = {"Bons de transport", "Annuaire des circuits", "Consignes de garde"}
        assert set(before.links) == permitted
        forbidden = (
            "Publier la mission",
            "Externe",
            "Nouvel onglet",
            "Télécharger",
            "Invisible",
            "Indisponible",
            "Zone désactivée",
            "Écrire",
        )
        for label in forbidden:
            with pytest.raises(ValueError):
                desk.follow(label, before.fingerprint)
        assert desk.observe().fingerprint == before.fingerprint
        desk.follow("Bons de transport", before.fingerprint)
        after = desk.observe()
        with pytest.raises(ValueError):
            desk.follow(f"Bon {case.subject}", before.fingerprint)
        assert desk.observe() == after


@browser
def test_ambiguous_visible_captions_fail_closed() -> None:
    case = build_case("cards", 29)
    pages = dict(case.pages)
    duplicate = f'<a href="/{case.proof_page}">Transports</a>'
    pages[case.start] = pages[case.start].replace("</main>", duplicate + "</main>")
    with Desk(replace(case, pages=pages), os.environ.get("CU_TEST_CHROMIUM")) as desk:
        desk.open(case.start)
        with pytest.raises(ValueError, match="ambigu"):
            desk.observe()


@browser
def test_permanently_noninteractive_link_is_journaled_for_review(tmp_path: Path) -> None:
    def unclickable(layout: str, seed: int) -> Case:
        case = build_case(layout, seed)
        pages = dict(case.pages)
        pages[case.start] = pages[case.start].replace(
            "</style>", "a { pointer-events: none }</style>"
        )
        return replace(case, pages=pages)

    journal = Journal(tmp_path / "offline.db")
    episode = start(journal, "cards", 17, "dom", case_factory=unclickable)
    result = run(
        journal,
        episode,
        case_factory=unclickable,
        executable_path=os.environ.get("CU_TEST_CHROMIUM"),
    )
    assert result.status == "review"
    assert result.moves == ()
    assert result.entries[-1].detail == {"reason": "screen_changed_or_ambiguous"}
    assert journal.load(episode.id) == result


@browser
def test_disconnected_browser_keeps_the_last_checkpoint(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "offline.db")
    binary = os.environ.get("CU_TEST_CHROMIUM")
    episode = run(journal, start(journal, "cards", 17, "dom"), steps=1, executable_path=binary)
    real_follow = Desk.follow

    def disconnect(desk: Desk, link: str, fingerprint: str) -> None:
        desk._page.context.browser.close()
        real_follow(desk, link, fingerprint)

    with (
        patch.object(Desk, "follow", disconnect),
        pytest.raises(import_module("playwright.sync_api").Error),
    ):
        run(journal, episode, executable_path=binary)
    checkpoint = journal.load(episode.id)
    assert checkpoint == episode
    assert run(journal, checkpoint, executable_path=binary).status == "verified"
