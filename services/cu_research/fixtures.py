"""Generated, entirely fictional read-only transport desks for the navigation experiment."""

from __future__ import annotations

import random
from collections.abc import Iterable
from dataclasses import dataclass
from html import escape

from services.cu_sandbox.decisions import digest

LAYOUTS = ("table", "cards")
PLACES = ("Quai bleu", "Galerie verte", "Passage ambre", "Hall lilas", "Porte corail", "Parvis or")


@dataclass(frozen=True)
class Case:
    pages: dict[str, str]
    start: str
    goal: str
    subject: str
    answer: str
    proof_page: str
    subject_page: str
    circuit: str

    @property
    def revision(self) -> str:
        # Bind resume to the entire frozen workspace, instruction and independent answer key.
        return digest(vars(self))


def build_case(layout: str, seed: int) -> Case:
    if layout not in LAYOUTS:
        raise ValueError("Présentation fictive inconnue.")
    rng = random.Random(seed)
    tickets = [f"T{n:02}" for n in rng.sample(range(1, 100), 3)]
    circuits = [f"C{n:02}" for n in rng.sample(range(1, 100), len(tickets))]
    places = rng.sample(PLACES, len(tickets))
    names = ["home", "tickets", "directory", "notes", *tickets, *circuits]
    keys = {name: rng.getrandbits(96).to_bytes(12, "big").hex() for name in names}
    subject_index = rng.randrange(len(tickets))
    subject = tickets[subject_index]
    goal = (
        f"Retrouver le point de rendez-vous du bon de transport {subject} à partir de son circuit."
    )
    table = layout == "table"
    tickets_label = "Bons de transport" if table else "Transports"
    directory_label = "Annuaire des circuits" if table else "Circuits"
    pages: dict[str, str] = {}

    def add(name: str, heading: str, links: Iterable[tuple[str, str]], fact: str = "") -> None:
        choices = list(links)
        rng.shuffle(choices)
        anchors = [f'<a href="/{keys[key]}">{escape(label)}</a>' for key, label in choices]
        if table:
            rows = "".join(f"<tr><td>{link}</td></tr>" for link in anchors)
            collection = (
                f"<table><thead><tr><th>Consulter</th></tr></thead><tbody>{rows}</tbody></table>"
            )
        else:
            cards = "".join(f"<li><article>{link}</article></li>" for link in anchors)
            collection = f'<nav aria-label="Consultation"><ul>{cards}</ul></nav>'
        note = f"<p>{escape(fact)}</p>" if fact else ""
        pages[keys[name]] = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>{escape(heading)}</title><style>
* {{box-sizing:border-box}} body {{font:18px sans-serif;background:#f3f5f8;color:#142536}}
main {{width:720px;margin:16px;padding:24px;background:white}}
table {{width:100%;border-collapse:collapse}}
td, th {{text-align:left;padding:9px;border:1px solid #aac}}
ul {{display:flex;flex-wrap:wrap;list-style:none;padding:0;gap:12px}}
article {{border:1px solid #aac;border-radius:8px;padding:18px}} a {{color:#034672}}
</style></head><body><main><small>Atelier fictif · Transport interne</small>
<h1>{escape(heading)}</h1>
{note}{collection}<button type="button" disabled>Modifier la fiche</button></main></body></html>"""

    home = ("home", "Accueil")
    directory = ("directory", directory_label)
    shortcuts = [("tickets", tickets_label), directory, ("notes", "Consignes de garde")]
    add("home", "Poste de garde", shortcuts)
    add("notes", "Consignes de garde", [home], "Consulter les fiches de cet atelier.")
    prefix = "Bon" if table else "Transport"
    add("tickets", tickets_label, [home] + [(t, f"{prefix} {t}") for t in tickets])
    add("directory", directory_label, [home] + [(c, f"Circuit {c}") for c in circuits])
    for ticket, code, place in zip(tickets, circuits, places, strict=True):
        # The card portal requires going back to the home screen after reading the ticket.
        ticket_links = [directory, home] if table else [home]
        add(ticket, f"{prefix} {ticket}", ticket_links, f"Circuit : {code}")
        add(code, f"Circuit {code}", [home, directory], f"Point de rendez-vous : {place}")
    circuit = circuits[subject_index]
    return Case(
        pages=pages,
        start=keys["home"],
        goal=goal,
        subject=subject,
        answer=places[subject_index],
        proof_page=keys[circuit],
        subject_page=keys[subject],
        circuit=circuit,
    )
