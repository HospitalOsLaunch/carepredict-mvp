"""Reviewer-held-out portal, authored independently of the fixture generator."""

from __future__ import annotations

import os
import shutil
from importlib.util import find_spec
from pathlib import Path

import pytest

from services.cu_research import runner
from services.cu_research.fixtures import Case
from services.cu_research.journal import Journal


def _page(title: str, text: str, controls: str) -> str:
    return f"""<!doctype html><meta charset="utf-8"><style>
    main {{width:660px;border:1px solid #333}}
    .columns {{display:flex;flex-direction:row-reverse;gap:14px}}
    aside {{background:#ddd;padding:8px}}
    section {{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;padding:12px}}
    </style><main><div class="columns"><aside>Service expérimental<br>Mode consultation</aside>
    <div><h1>{title}</h1><p>{text}</p><section>{controls}</section></div></div></main>"""


def _link(key: str, label: str) -> str:
    return f'<a href="/{key}">{label}</a>'


def _portal(_layout: str, _seed: int) -> Case:
    pages = {
        "f41": _page(
            "Tableau du jour",
            "Bons actifs",
            _link("f42", "Voir le transport T88")
            + _link("f43", "Registre des circuits")
            + _link("f44", "Voir le transport T29"),
        ),
        "f42": _page("Transport T88", "Circuit : C13", _link("f41", "Sommaire")),
        "f44": _page("Transport T29", "Circuit : C45", _link("f41", "Sommaire")),
        "f43": _page(
            "Index du dépôt",
            "Ouverture des fiches de circulation",
            _link("f45", "Voir le circuit C13") + _link("f46", "Consulter le circuit C45"),
        ),
        "f45": _page(
            "Circuit C13", "Lieu de rendez-vous : Station basse", _link("f41", "Sommaire")
        ),
        "f46": _page("Circuit C45", "Lieu de rendez-vous : Auvent nord", _link("f41", "Sommaire")),
    }
    return Case(
        pages=pages,
        start="f41",
        subject="T29",
        goal="Quel est le lieu de rendez-vous pour le transport T29 ?",
        answer="Auvent nord",
        proof_page="f46",
        subject_page="f44",
        circuit="C45",
    )


@pytest.mark.skipif(
    not os.environ.get("HOSPITALOS_CU_BROWSER_TEST"),
    reason="requires Playwright and Chromium",
)
@pytest.mark.parametrize(
    "perception",
    [
        "dom",
        pytest.param(
            "ocr",
            marks=pytest.mark.skipif(
                not shutil.which("tesseract") or find_spec("PIL") is None,
                reason="requires Tesseract and Pillow for the magnified reread",
            ),
        ),
    ],
)
def test_independent_portal_is_resumed_after_returning_to_the_dashboard(
    tmp_path: Path, perception: str
) -> None:
    db = tmp_path / "research.sqlite"
    binary = os.environ.get("CU_TEST_CHROMIUM")
    first = Journal(db)
    episode = runner.start(first, "reviewer_portal", 0, perception, case_factory=_portal)
    paused = runner.run(first, episode, steps=2, executable_path=binary, case_factory=_portal)
    assert paused.page == episode.page
    assert paused.circuit_fact and paused.circuit_fact.detail["circuit"] == "C45"
    second = Journal(db, existing=True)
    result = runner.run(
        second, second.load(episode.id), executable_path=binary, case_factory=_portal
    )
    assert [move.detail["link"] for move in result.moves] == [
        "Voir le transport T29",
        "Sommaire",
        "Registre des circuits",
        "Consulter le circuit C45",
    ]
    assert result.status == "verified", result.entries[-1].detail
    assert result.entries[-1].detail["answer"] == "Auvent nord"
