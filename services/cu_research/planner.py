"""Offline reference policy for a read-only transport enquiry on a rendered desk."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class View:
    """Public observation. It has no locator, page identifier or expected next step."""

    title: str
    text: str
    links: tuple[str, ...]
    png: bytes


@dataclass(frozen=True)
class Memory:
    circuit: str | None
    history: tuple[str, ...]


@dataclass(frozen=True)
class Choice:
    kind: Literal["follow", "answer", "stop"]
    value: str


def _words(text: str) -> str:
    """Fold accents, dashes and whitespace for matching only. Return original labels."""
    chars = unicodedata.normalize("NFKD", text.casefold())
    unaccented = "".join(c for c in chars if not unicodedata.combining(c))
    # Keep words from other scripts; removing them could silently accept an extra instruction.
    return re.sub(r"[\W_]+", " ", unaccented).strip()


def supports_goal(goal: str, subject: str) -> bool:
    """Accept the supported read intent only when it names this transport record."""
    if not re.fullmatch(r"T[0-9]+", subject):
        return False
    record = rf"(?:du|pour le) (?:bon(?: de transport)?|transport) {subject.lower()}"
    pattern = (
        r"(?:trouver|retrouver|rechercher|indiquer|consulter|identifier|quel est) le "
        rf"(?:point|lieu) de rendez vous {record}"
        r"(?: (?:a partir de|en consultant) son circuit)?"
    )
    return bool(re.fullmatch(pattern, _words(goal)))


def _record(title: str, code: str, prefix: str) -> bool:
    return re.findall(rf"\b{prefix}[0-9]+\b", title.upper()) == [code]


def _field(text: str, name: str) -> str | None:
    # A Chromium inner_text newline delimits a field. Refuse missing or repeated values.
    values = re.findall(
        rf"^[^\S\n]*{name}[^\S\n]*:[^\S\n]*([^\n]*)$",
        text,
        flags=re.MULTILINE | re.IGNORECASE,
    )
    if len(values) != 1:
        return None
    return values[0].strip() or None


def read_circuit(subject: str, view: View) -> str | None:
    """Extract evidence only from the detail sheet for this exact subject."""
    if not _record(view.title, subject, "T") or not re.search(
        r"\b(?:bon|transport)\b", _words(view.title)
    ):
        return None
    if set(re.findall(r"\bT[0-9]+\b", view.text.upper())) - {subject}:
        return None
    circuit = _field(view.text, "Circuit")
    if circuit and re.fullmatch(r"C[0-9]+", circuit):
        return circuit
    return None


def read_meeting_point(circuit: str, view: View) -> str | None:
    """Bind the visible field to an unambiguous heading and a single circuit record."""
    if not _record(view.title, circuit, "C") or not re.search(r"\bcircuit\b", _words(view.title)):
        return None
    if set(re.findall(r"\bC[0-9]+\b", view.text.upper())) - {circuit}:
        return None
    return _field(view.text, r"(?:Point|Lieu) de rendez[- ]vous")


def _select(view: View, *patterns: str) -> Choice:
    # More specific information wins, but two links at the same rank require review.
    for pattern in patterns:
        matches = [label for label in view.links if re.fullmatch(pattern, _words(label))]
        if matches:
            if len(matches) == 1:
                return Choice("follow", matches[0])
            return Choice("stop", "Plusieurs liens correspondent à la même recherche.")
    return Choice("stop", "Aucun lien visible ne permet de poursuivre la recherche.")


def choose(goal: str, subject: str, view: View, memory: Memory) -> Choice:
    """Choose one visible link or read one field. No fixture graph or answer key."""
    if not supports_goal(goal, subject):
        return Choice("stop", "Objectif de consultation non pris en charge.")

    circuit = memory.circuit
    if _record(view.title, subject, "T"):
        observed = read_circuit(subject, view)
        if observed is None or (circuit is not None and observed != circuit):
            return Choice("stop", "Circuit du bon absent ou ambigu.")
        circuit = observed
    if circuit is None:
        return _select(
            view,
            rf"(?:(?:consulter|voir) (?:le )?)?(?:(?:bon(?: de transport)?|transport) )?"
            rf"{subject.lower()}",
            r"(?:(?:liste|registre) des? )?(?:bons(?: de transport)?|transports)",
        )

    if not re.fullmatch(r"C[0-9]+", circuit):
        return Choice("stop", "Circuit mémorisé invalide.")
    if _record(view.title, circuit, "C") and re.search(r"\bcircuit\b", _words(view.title)):
        answer = read_meeting_point(circuit, view)
        if answer:
            return Choice("answer", answer)
        return Choice("stop", "Point de rendez-vous absent ou ambigu.")
    return _select(
        view,
        rf"(?:(?:consulter|voir) (?:le )?)?(?:circuit )?{circuit.lower()}",
        r"(?:(?:annuaire|liste|registre) des )?circuits",
        r"(?:retour (?:a l )?)?(?:accueil|sommaire)",
    )
