"""Browser boundary of the read-only laboratory, independent from the sandbox write worker."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from services.cu_research.desk import Desk
from services.cu_research.fixtures import build_case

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
    <button>Écrire</button>"""
    pages[case.start] = pages[case.start].replace("</main>", extra_controls + "</main>")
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
