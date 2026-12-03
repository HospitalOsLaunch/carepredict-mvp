"""Read-only search before opening the leased workstation of an approved command."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from services.cu_research.desk import Desk, Observation
from services.cu_research.planner import View
from services.cu_sandbox import replay
from services.cu_sandbox.ledger import Ledger, Refused, canonical, digest
from services.cu_sandbox.memory_types import WorkerMemory
from services.cu_sandbox.portal import Catalog, catalog
from services.cu_sandbox.workflows import expected_target, layout

MAX_LINKS = 8


def _authorize(
    ledger: Ledger, db: sqlite3.Connection, episode: str, token: str, command: str
) -> None:
    intent = ledger.owner(db, episode, token)
    if (
        digest(intent) != command
        or ledger.task(db, episode)["phase"] != "running"
        or ledger.order(db, episode) is not None
        or ledger.ambiguous(db, episode)
        or not ledger.timely(intent)
    ):
        raise Refused("La consultation ne correspond plus à une commande exécutable.")
    ledger.check_approval(db, episode, intent)


@dataclass
class Trail:
    """Reconstruct the cursor only from committed observations of the same approved order."""

    page: str
    screen: str | None = None
    source_screen: str | None = None
    system: str | None = None
    links: tuple[str, ...] = ()
    seq: int = 0

    def remember(self, step: dict[str, Any], book: Catalog) -> None:
        if (
            step["from"] != self.page
            or (self.screen is not None and step["screen"] != self.screen)
            or step["to"] not in book.pages
            or len(self.links) >= MAX_LINKS
        ):
            raise Refused("Historique du parcours incohérent.")
        if step["system"] != self.system:
            if self.system or self.page != book.action_page or step["system"] != book.system:
                raise Refused("Le poste mémorisé ne correspond pas à la fiche approuvée.")
            self.system = step["system"]
            self.source_screen = step["screen"]
        self.links = (*self.links, step["link"])
        self.page = step["to"]
        self.screen = step["next_screen"]


def _record(
    ledger: Ledger,
    episode: str,
    token: str,
    trail: Trail,
    event: str,
    detail: dict[str, Any],
    observation: Observation | None = None,
) -> None:
    with ledger.tx() as db:
        _authorize(ledger, db, episode, token, detail["command"])
        latest = db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM audit WHERE episode=? AND event GLOB 'navigation_*'",
            (episode,),
        ).fetchone()[0]
        if latest != trail.seq:
            raise Refused("Une autre exécution a avancé dans le parcours.")
        trail.seq = ledger.event(db, episode, event, canonical(detail))
        if observation is not None:
            replay.append(db, ledger.clock(), episode, "navigate", png=observation.png)


def prepare(
    ledger: Ledger,
    episode: str,
    token: str,
    intent: dict[str, str],
    planner: object,
    executable_path: str | None,
) -> WorkerMemory:
    book = catalog(intent)
    binding = {"command": digest(intent), "revision": book.revision, "goal": book.goal}
    trail = Trail(book.start)
    visited: set[tuple[str, str | None]] = {(book.start, None)}
    with ledger.reader() as db:
        _authorize(ledger, db, episode, token, binding["command"])
        for row in db.execute(
            "SELECT seq,event,detail FROM audit WHERE episode=? "
            "AND event GLOB 'navigation_*' ORDER BY seq",
            (episode,),
        ):
            trail.seq = row["seq"]
            if row["event"] != "navigation_step":
                continue
            step = json.loads(row["detail"])
            if any(step.get(key) != value for key, value in binding.items()):
                raise Refused("Le catalogue ou la commande diffère du parcours enregistré.")
            trail.remember(step, book)
            visited.add((trail.page, trail.system))

    # This Chromium context can render the local directory but never receives a lease or API URL.
    with Desk(book, executable_path) as desk:
        if trail.source_screen:
            desk.open(book.action_page)
            source = desk.observe()
            if (
                source.fingerprint != trail.source_screen
                or book.read_system(source) != trail.system
            ):
                raise Refused("La fiche à l’origine du poste mémorisé a changé.")
        desk.open(trail.page)
        seen = desk.observe()
        if seen.page != trail.page or (trail.screen and seen.fingerprint != trail.screen):
            raise Refused("Le dernier écran du parcours a changé.")
        if trail.links:
            _record(
                ledger,
                episode,
                token,
                trail,
                "navigation_resumed",
                {
                    **binding,
                    "system": trail.system,
                    "screen": seen.fingerprint,
                },
            )

        while True:
            system = book.read_system(seen) or trail.system
            memory = WorkerMemory(book.goal, system, trail.links)
            if book.verify_destination(seen, trail.system):
                _record(
                    ledger,
                    episode,
                    token,
                    trail,
                    "navigation_ready",
                    {
                        **binding,
                        "system": trail.system,
                        "screen": seen.fingerprint,
                    },
                    seen,
                )
                return memory
            if len(trail.links) >= MAX_LINKS:
                raise Refused("Limite de navigation atteinte.")
            view = View(seen.title, seen.text, seen.links, seen.png)
            navigate = getattr(planner, "navigate", None)
            # Older deterministic planners implement only the choice on a recognized write desk.
            link = navigate(view, memory) if navigate else book.reference_link(seen, system)
            if not isinstance(link, str) or seen.links.count(link) != 1:
                raise Refused("Lien de consultation absent ou ambigu.")
            desk.follow(link, seen.fingerprint)
            after = desk.observe()
            # A wrong turn must not become the permanent resume point of an approved order.
            # Promote only a matching source, a directory containing the remembered desk,
            # or a destination whose visible actions establish the requested handoff.
            usable = (
                book.read_system(after) is not None
                or (system is not None and after.links.count(system) == 1)
                or book.verify_destination(after, system)
            )
            if (after.page, system) in visited or not usable:
                raise Refused("Parcours circulaire ou poste incompatible.")
            detail = {
                **binding,
                "system": system,
                "link": link,
                "from": seen.page,
                "screen": seen.fingerprint,
                "to": after.page,
                "next_screen": after.fingerprint,
            }
            _record(ledger, episode, token, trail, "navigation_step", detail, seen)
            trail.remember(detail, book)
            visited.add((trail.page, trail.system))
            seen = after


def selected_memory(
    ledger: Ledger,
    episode: str,
    token: str,
    intent: dict[str, str],
    memory: WorkerMemory,
    selected: str | None,
    screen: str,
) -> WorkerMemory:
    """A prior browser's selection is ephemeral. Only this live selection can reach confirmation."""
    spec = layout(intent["action"])
    if selected != expected_target(intent) or memory.system != spec["system"]:
        raise Refused("La sélection visible ou le poste diffère de la commande approuvée.")
    label = dict(spec["choices"])[selected]
    with ledger.tx() as db:
        command = digest(intent)
        _authorize(ledger, db, episode, token, command)
        ledger.event(
            db,
            episode,
            "navigation_selected",
            canonical(
                {
                    "command": command,
                    "goal": memory.goal,
                    "system": memory.system,
                    "target": selected,
                    "screen": screen,
                }
            ),
        )
    return WorkerMemory(
        memory.goal, memory.system, (*memory.history, f"Sélection vérifiée : {label}")
    )
