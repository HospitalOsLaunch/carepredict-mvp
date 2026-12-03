"""Pixel perception, including real local Chromium + Tesseract when enabled."""

from __future__ import annotations

import base64
import importlib.util
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from services.cu_research import ReaderUnavailable
from services.cu_research.desk import Desk, Observation
from services.cu_research.fixtures import LAYOUTS, build_case
from services.cu_research.journal import Journal
from services.cu_research.ocr import from_pixels, retry_view
from services.cu_research.planner import Memory, View, choose, read_circuit
from services.cu_research.runner import follow, start
from services.cu_sandbox.ledger import Refused

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAAAAABzQ+pjAAAAD0lEQVR4nGP8z8DAxADBAAslAQWcNuNiAAAAAElFTkSuQmCC"
)
TSV = b"""level\tblock_num\tpar_num\tline_num\theight\ttext
5\t1\t1\t1\t11\tAtelier
5\t2\t1\t1\t25\tBon
5\t2\t1\t1\t25\tT42
5\t3\t1\t1\t13\tAccueil
"""


class PixelReaderTest(unittest.TestCase):
    def test_only_pixels_supply_facts_and_filter_the_visible_links(self) -> None:
        view = View("Transport T03", "Circuit : C99", ("Accueil", "Circuit C99", "T4"), PNG)
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=TSV)):
            result = from_pixels(view)
        self.assertEqual(result.title, "Bon T42")
        self.assertEqual(result.text, "Atelier\nBon T42\nAccueil")
        self.assertEqual(result.links, ("Accueil",))

    def test_rejects_bad_image_before_starting_the_local_engine(self) -> None:
        with patch("subprocess.run") as run, self.assertRaises(Refused):
            from_pixels(View("Invisible", "Invisible", (), b""))
        run.assert_not_called()

    def test_missing_engine_or_empty_ocr_never_falls_back_to_dom(self) -> None:
        view = View("Transport T03", "Circuit : C99", (), PNG)
        with (
            patch("subprocess.run", side_effect=FileNotFoundError),
            self.assertRaises(ReaderUnavailable),
        ):
            from_pixels(view)
        empty = subprocess.CompletedProcess([], 0, stdout=b"")
        with patch("subprocess.run", return_value=empty), self.assertRaises(Refused):
            from_pixels(view)

    def test_second_read_cannot_erase_an_ambiguity_or_conflicting_fact(self) -> None:
        goal = "Retrouver le point de rendez-vous du bon de transport T42 à partir de son circuit."
        second = View("Bon T42", "Bon T42\nCircuit : C08", ("Accueil",), PNG)
        for text, memory in (
            ("Bon T42\nCircuit : C18", Memory("C08", ())),
            ("Bon T42\nCircuit : CO8\nCircuit : C08", Memory(None, ())),
            ("Bon T42\nAutre bon T03\nCircuit : CO8", Memory(None, ())),
        ):
            first = View("Bon T42", text, ("Accueil",), PNG)
            with (
                self.subTest(text=text),
                patch("services.cu_research.ocr._recognize", return_value=second),
            ):
                self.assertEqual(retry_view(goal, "T42", memory, first, first.links), first)

        ambiguous = View(
            "Accueil", "Bons de transport\nTransports", ("Bons de transport", "Transports"), PNG
        )
        with patch("services.cu_research.ocr._recognize") as recognize:
            self.assertEqual(
                retry_view(goal, "T42", Memory(None, ()), ambiguous, ambiguous.links), ambiguous
            )
        recognize.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "optional magnification uses Pillow")
    def test_second_read_recovers_only_a_grounded_link_or_an_illegible_token(self) -> None:
        goal = "Retrouver le point de rendez-vous du bon de transport T42 à partir de son circuit."
        first = View("Bon T42", "Bon T42\nCircuit : CO8", ("Accueil",), PNG)
        second = View("Bon T42", "Bon T42\nCircuit : C08", ("Accueil",), PNG)
        with patch("services.cu_research.ocr._recognize", return_value=second):
            view = retry_view(goal, "T42", Memory(None, ()), first, first.links)
        self.assertEqual(read_circuit("T42", view), "C08")

        first = View("Transports", "Bon T41\nBon T4Z", ("Bon T41",), PNG)
        second = View("Transports", "Bon T42", ("Bon T42",), PNG)
        labels = ("Bon T41", "Bon T42", "Masqué")
        with patch("services.cu_research.ocr._recognize", return_value=second):
            view = retry_view(goal, "T42", Memory(None, ()), first, labels)
        self.assertEqual(view.links, ("Bon T41", "Bon T42"))
        self.assertEqual(view.png, first.png)

    @unittest.skipUnless(
        os.getenv("HOSPITALOS_CU_BROWSER_TEST") and shutil.which("tesseract"),
        "requires Chromium and Tesseract with English language data",
    )
    def test_two_rendered_layouts_using_pixels_with_no_dom_text(self) -> None:
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                case = build_case(layout, 42)
                memory = Memory(None, ())
                with Desk(case, executable_path=os.getenv("CU_TEST_CHROMIUM")) as desk:
                    desk.open(case.start)
                    for _ in range(10):
                        screen = desk.observe()
                        view = from_pixels(View("", "", screen.links, screen.png))
                        circuit = read_circuit(case.subject, view) or memory.circuit
                        decision = choose(case.goal, case.subject, view, memory)
                        if decision.kind == "answer":
                            self.assertEqual(screen.page, case.proof_page)
                            self.assertEqual(decision.value, case.answer)
                            break
                        self.assertEqual(decision.kind, "follow", (view.title, view.text, decision))
                        desk.follow(decision.value, screen.fingerprint)
                        memory = Memory(circuit, (*memory.history, decision.value))
                    else:
                        self.fail("Le parcours visuel a dépassé son budget.")


def test_ocr_omitting_a_conflicting_source_field_cannot_commit_a_fact(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "source.sqlite")
    episode = start(journal, "cards", 17, "ocr")
    case = build_case("cards", 17)
    title = f"Transport {case.subject}"
    perceived = View(title, f"{title}\nCircuit : {case.circuit}", ("Accueil",), PNG)
    original = Observation(
        case.subject_page, title, perceived.text + "\nCircuit : C999", perceived.links, "stamp", PNG
    )
    desk = Mock(spec=Desk)
    result = follow(journal, episode, desk, original, perceived, "Accueil", None)
    assert result.status == "review"
    assert result.entries[-1].detail["reason"] == "conflicting_fact"
    assert result.circuit_fact is None
    desk.follow.assert_not_called()
