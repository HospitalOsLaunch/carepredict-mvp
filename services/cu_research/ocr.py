"""Read the synthetic screen with local Tesseract. No DOM text is used as evidence."""

from __future__ import annotations

import csv
import io
import re
import subprocess
import unicodedata
from itertools import groupby
from statistics import median

from services.cu_research import ReaderUnavailable
from services.cu_research.planner import Memory, View, choose, read_circuit
from services.cu_sandbox.ledger import Refused
from services.cu_sandbox.replay import image_ok


def _tokens(text: str) -> str:
    # Normalize typography for matching an already-allowed label, never repair record identifiers.
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def from_pixels(view: View) -> View:
    """Recover text and a typographic heading, and intersect OCR labels with allowed links."""
    if not image_ok(view.png):
        raise Refused("Capture hors limites pour la lecture OCR.")
    return _recognize(view.png, view.png, view.links)


def _recognize(image: bytes, original: bytes, allowed: tuple[str, ...]) -> View:
    try:
        # Sparse-text mode yields separate text lines for links laid out in cards or in a table.
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
            input=image,
            capture_output=True,
            check=True,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise ReaderUnavailable("Tesseract local introuvable.") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ReaderUnavailable("Lecture OCR locale indisponible.") from exc

    lines: list[str] = []
    sizes: list[float] = []
    try:
        table = csv.DictReader(
            io.StringIO(result.stdout.decode("utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE
        )
        words = (row for row in table if row["level"] == "5" and row["text"].strip())
        for _, group in groupby(words, lambda r: (r["block_num"], r["par_num"], r["line_num"])):
            line = list(group)
            heights = [int(r["height"]) for r in line if any(c.isalnum() for c in r["text"])]
            if heights:
                lines.append(" ".join(r["text"] for r in line))
                sizes.append(median(heights))
    except (UnicodeError, ValueError, KeyError, TypeError, csv.Error) as exc:
        raise Refused("Sortie OCR illisible.") from exc
    if not lines:
        raise Refused("Aucun texte lisible sur la capture.")

    # Use the largest typical glyph height. A tie keeps the first such line in reading order.
    title = lines[sizes.index(max(sizes))]
    visible = [" " + _tokens(line) + " " for line in lines]
    links = tuple(
        label for label in allowed if any(" " + _tokens(label) + " " in line for line in visible)
    )
    return View(title, "\n".join(lines), links, original)


def retry_view(
    goal: str, subject: str, memory: Memory, first: View, visible_links: tuple[str, ...]
) -> View:
    """One magnified reread after abstention. Never discard contrary links or a valid first fact."""
    first_choice = choose(goal, subject, first, memory)
    if first_choice.kind != "stop" or not image_ok(first.png):
        return first
    # A missing visual anchor or one unreadable field is eligible; a tie or unsupported
    # objective remains binding. These two causes originate in the offline reference policy.
    if first_choice.value not in {
        "Aucun lien visible ne permet de poursuivre la recherche.",
        "Circuit du bon absent ou ambigu.",
    }:
        return first
    try:
        from PIL import Image

        with Image.open(io.BytesIO(first.png)) as frame:
            # Input dimensions are bounded by image_ok. OCR works on a private grayscale copy.
            gray = frame.convert("L")
            enlarged = gray.resize((gray.width * 3, gray.height * 3), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            enlarged.save(buf, format="PNG")
        second = _recognize(buf.getvalue(), first.png, visible_links)
    except ReaderUnavailable:
        raise
    except (ImportError, OSError, Refused):
        return first

    # A new reading may add a visual anchor, but must never erase a previous competitor.
    links = tuple(label for label in visible_links if label in first.links or label in second.links)
    candidate = View(first.title, first.text, links, first.png)
    if choose(goal, subject, candidate, memory).kind == "follow":
        return candidate

    # Only replace an illegible circuit token on an otherwise unambiguous transport sheet.
    # Both readings independently identify the subject. Two fields or a valid code stay binding.
    fields = re.findall(r"^\s*Circuit[^\S\n]*:[^\S\n]*(.*)$", first.text, re.M | re.I)
    subjects = re.findall(r"\bT[0-9]+\b", first.title.upper())
    if not (
        subjects == [subject]
        and set(re.findall(r"\bT[0-9]+\b", first.text.upper())) == {subject}
        and len(fields) == 1
        and re.fullmatch(r"C[A-Z0-9]+", fields[0].strip(), re.I)
        and not re.fullmatch(r"C[0-9]+", fields[0].strip(), re.I)
        and read_circuit(subject, second) is not None
    ):
        return first
    return View(second.title, second.text, links, first.png)
