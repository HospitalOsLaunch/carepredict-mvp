"""Research episodes in the PR #57 append-only audit journal, with no operational tasks."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from services.cu_sandbox.ledger import Ledger, Refused, canonical

PREFIX = "navigation-"
FORMAT = "cu-navigation/v1"


class StaleRevision(Refused):
    """Another process has already advanced this read-only episode."""


@dataclass(frozen=True)
class Mission:
    layout: str
    seed: int
    revision: str
    goal: str
    subject: str
    start: str
    perception: str
    model: str | None = None


@dataclass(frozen=True)
class Entry:
    seq: int
    at: str
    event: str
    detail: dict[str, Any]


@dataclass(frozen=True)
class Episode:
    id: UUID
    mission: Mission
    entries: tuple[Entry, ...]

    @property
    def status(self) -> str:
        return {"nav_verified": "verified", "nav_review": "review", "nav_cycle": "review"}.get(
            self.entries[-1].event, "running"
        )

    @property
    def moves(self) -> tuple[Entry, ...]:
        return tuple(entry for entry in self.entries if entry.event in {"nav_follow", "nav_cycle"})

    @property
    def page(self) -> str:
        return str(self.moves[-1].detail["to"]) if self.moves else self.mission.start

    @property
    def circuit_fact(self) -> Entry | None:
        return next((move for move in self.moves if "circuit" in move.detail), None)


class Journal:
    def __init__(self, path: Path, *, existing: bool = False):
        # Ledger initialization prunes operational playback. Never open it on a desk DB.
        if existing and not path.is_file():
            raise Refused("Journal de recherche introuvable.")
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables and not existing:
                db.execute("CREATE TABLE nav_format(version TEXT PRIMARY KEY)")
                db.execute("INSERT INTO nav_format VALUES(?)", (FORMAT,))
            elif "nav_format" not in tables or db.execute(
                "SELECT version FROM nav_format"
            ).fetchall() != [(FORMAT,)]:
                raise Refused("Utiliser un fichier SQLite dédié à la recherche de navigation.")
        self.ledger = Ledger(path, lambda: datetime.now(UTC))

    def start(self, mission: Mission) -> Episode:
        identifier = uuid4()
        with self.ledger.tx() as db:
            self.ledger.event(
                db, PREFIX + str(identifier), "nav_started", canonical(asdict(mission))
            )
        return self.load(identifier)

    def load(self, identifier: UUID) -> Episode:
        with self.ledger.reader() as db:
            rows = db.execute(
                "SELECT seq,at,event,detail FROM audit WHERE episode=? ORDER BY seq",
                (PREFIX + str(identifier),),
            ).fetchall()
        entries = tuple(Entry(r["seq"], r["at"], r["event"], json.loads(r["detail"])) for r in rows)
        if not entries or entries[0].event != "nav_started":
            raise Refused("Épisode de navigation introuvable.")
        return Episode(identifier, Mission(**entries[0].detail), entries)

    def append(self, episode: Episode, event: str, **detail: Any) -> Episode:
        key = PREFIX + str(episode.id)
        if episode.status != "running" or event not in {
            "nav_follow",
            "nav_cycle",
            "nav_verified",
            "nav_review",
            "nav_paused",
        }:
            raise Refused("Transition de navigation interdite.")
        with self.ledger.tx() as db:
            current = db.execute("SELECT MAX(seq) FROM audit WHERE episode=?", (key,)).fetchone()
            if current[0] != episode.entries[-1].seq:
                raise StaleRevision("Cet épisode a progressé dans une autre session.")
            seq = self.ledger.event(db, key, event, canonical(detail))
            at = db.execute("SELECT at FROM audit WHERE seq=?", (seq,)).fetchone()[0]
            entry = Entry(seq, at, event, detail)
        return Episode(episode.id, episode.mission, (*episode.entries, entry))
