"""Read-only directory of the synthetic workstations available to the approved worker."""

from __future__ import annotations

import random
from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from services.cu_sandbox.decisions import digest
from services.cu_sandbox.workflows import CASES, CLEANING, expected_target, layout

if TYPE_CHECKING:
    from services.cu_research.desk import Observation

HOME = "Catalogue des actions"
DIRECTORY = "Annuaire des postes"
OWNER = "Poste responsable"
OPERATIONS = "Actions disponibles"


@dataclass(frozen=True)
class Catalog:
    pages: dict[str, str]
    start: str
    goal: str
    action_title: str
    system: str
    action_page: str
    destination: str

    @property
    def revision(self) -> str:
        return digest(vars(self))

    def read_system(self, observation: Observation) -> str | None:
        if observation.page != self.action_page or observation.title != self.action_title:
            return None
        fields = [
            line.strip()
            for line in observation.text.splitlines()
            if line.strip().casefold().startswith(OWNER.casefold())
        ]
        if len(fields) != 1 or not fields[0].startswith(f"{OWNER} : "):
            return None
        observed = fields[0].removeprefix(f"{OWNER} : ")
        return observed if observed == self.system else None

    def verify_destination(self, observation: Observation, remembered: str | None) -> bool:
        if (
            remembered != self.system
            or observation.page != self.destination
            or observation.title != remembered
        ):
            return False
        lines = [line.strip() for line in observation.text.splitlines()]
        if lines.count(OPERATIONS) != 1:
            return False
        return lines[lines.index(OPERATIONS) + 1 :].count(self.action_title) == 1

    def reference_link(self, observation: Observation, remembered: str | None) -> str:
        """Deterministic test policy. Only the goal, visible labels and retained fact guide it."""
        if observation.title == HOME:
            label = self.action_title
        elif observation.title == self.action_title:
            label = DIRECTORY
        elif observation.title == DIRECTORY and remembered:
            label = remembered
        else:
            raise ValueError(
                "La consultation requiert un poste identifié sur la fiche de l’action."
            )
        if observation.links.count(label) != 1:
            raise ValueError("Lien de consultation absent ou ambigu.")
        return label


def _document(title: str, content: str, cards: bool) -> str:
    style = "cards" if cards else "list"
    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>{escape(title)}</title><style>
* {{ box-sizing:border-box }}
body {{ margin:0; background:#eff2f5; color:#14283e; font:18px/1.4 sans-serif }}
main {{ width:900px; padding:24px; background:white }}
small {{ color:#435a70 }} h1 {{ font-size:28px }} h2 {{ font-size:20px }}
nav {{ display:grid; gap:8px }}
.cards nav {{ grid-template-columns:repeat(2,minmax(0,1fr)) }}
a {{ padding:8px 14px; color:#044b71; border-bottom:1px solid #b9c6d4 }}
.cards a {{ border:1px solid #b9c6d4; border-radius:8px; padding:14px }}
</style></head><body><main class="{style}"><small>Postes fictifs · Consultation</small>
<h1>{escape(title)}</h1>{content}</main></body></html>"""


def catalog(intent: dict[str, str]) -> Catalog:
    specs = {action: layout(action) for action in (*CASES, CLEANING)}
    selected = specs.get(intent.get("action", ""))
    if selected is None:
        raise ValueError("Action absente du catalogue des postes fictifs.")

    # Vary arrangement per exercise, independently of which action the operator selects.
    # Only public labels from the desk contracts are rendered on the offline pages.
    rng = random.Random(digest(intent.get("site", "")))
    cards = rng.choice((True, False))
    action_keys = {action: digest(["action", action]) for action in specs}
    systems: dict[str, list[str]] = {}
    for spec in specs.values():
        systems.setdefault(spec["system"], []).append(spec["title"])
    system_keys = {system: digest(["system", system]) for system in systems}
    start, directory = digest(HOME), digest(DIRECTORY)

    def links(items: list[tuple[str, str]]) -> str:
        rng.shuffle(items)
        anchors = "".join(f'<a href="/{key}">{escape(label)}</a>' for key, label in items)
        return f"<nav>{anchors}</nav>"

    actions = [(action_keys[key], spec["title"]) for key, spec in specs.items()]
    desks = [(key, system) for system, key in system_keys.items()]
    pages = {
        start: _document(HOME, links(actions), cards),
        directory: _document(DIRECTORY, links(desks), cards),
    }
    for action, spec in specs.items():
        owner = f"<p>{OWNER} : {escape(spec['system'])}</p>"
        navigation = links([(directory, DIRECTORY), (start, HOME)])
        pages[action_keys[action]] = _document(spec["title"], owner + navigation, cards)
    for system, titles in systems.items():
        rows = "".join(f"<li>{escape(title)}</li>" for title in titles)
        pages[system_keys[system]] = _document(
            system, f"<h2>{OPERATIONS}</h2><ul>{rows}</ul>", cards
        )

    title = selected["title"]
    choice = dict(selected["choices"])[expected_target(intent)]
    return Catalog(
        pages=pages,
        start=start,
        goal=(
            f"Réaliser l’action approuvée « {title} » pour « {choice} ». "
            "Retrouver le poste responsable dans l’annuaire, vérifier sa fiche "
            "puis contrôler la sélection et relire le reçu."
        ),
        action_title=title,
        system=selected["system"],
        action_page=action_keys[intent["action"]],
        destination=system_keys[selected["system"]],
    )
