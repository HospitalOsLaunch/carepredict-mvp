"""Research episodes in the PR #57 append-only audit journal, with no operational tasks."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from services.cu_sandbox.ledger import (
    AUDIT_TABLE,
    Refused,
    append_audit,
    audit_transaction,
    canonical,
)

PREFIX = "navigation-"
FORMAT = "cu-navigation/v1"
FOREIGN_AUDIT = "episode NOT GLOB 'navigation-*' OR event NOT GLOB 'nav_*'"
# The first v1 release initialized the whole desk schema before recording nav_* events.
# An empty legacy table can stay in place. Its contents always belong to the desk.
LEGACY_TABLES = frozenset(
    {
        "exercises",
        "tasks",
        "desk_orders",
        "cu_objects",
        "cu_operators",
        "cu_dispatch_proofs",
        "cu_evidence",
        "cu_snapshots",
        "cu_results",
        "cu_viewers",
        "cu_steps",
    }
)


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
        self.path = path
        if existing:
            if not path.is_file():
                raise Refused("Journal de recherche introuvable.")
            with self._reader():
                pass
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with audit_transaction(path) as db:
                self._validate(db, initialize=True)

    @staticmethod
    def _validate(db: sqlite3.Connection, *, initialize: bool = False) -> None:
        objects = db.execute(
            "SELECT name,type FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' AND type!='index'"
        ).fetchall()
        if not objects and initialize:
            db.execute("CREATE TABLE nav_format(version TEXT PRIMARY KEY)")
            db.execute("INSERT INTO nav_format VALUES(?)", (FORMAT,))
            db.execute(AUDIT_TABLE)
            db.execute("CREATE INDEX cu_audit_episode ON audit(episode,seq)")
            # Keep isolation checks independent of the number of completed research episodes.
            db.execute(f"CREATE INDEX nav_foreign_history ON audit(seq) WHERE {FOREIGN_AUDIT}")
            return
        tables = {r[0] for r in objects if r[1] == "table"}
        if (
            len(tables) != len(objects)
            or not {"nav_format", "audit"} <= tables
            or tables - LEGACY_TABLES - {"nav_format", "audit"}
            or [r[0] for r in db.execute("SELECT version FROM nav_format")] != [FORMAT]
        ):
            raise Refused("Utiliser un fichier SQLite dédié à la recherche de navigation.")
        # Only names from a fixed set become identifiers. Never purge or migrate a mixed DB.
        if (
            any(
                db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                for table in sorted(tables & LEGACY_TABLES)
            )
            or db.execute(f"SELECT 1 FROM audit WHERE {FOREIGN_AUDIT} LIMIT 1").fetchone()
        ):
            raise Refused("Le journal contient des données du poste opérationnel.")

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            self._validate(db)
            yield db

    @contextmanager
    def _writer(self) -> Iterator[sqlite3.Connection]:
        with audit_transaction(self.path) as db:
            self._validate(db)
            yield db

    def start(self, mission: Mission) -> Episode:
        identifier = uuid4()
        with self._writer() as db:
            append_audit(
                db,
                PREFIX + str(identifier),
                datetime.now(UTC),
                "nav_started",
                canonical(asdict(mission)),
            )
        return self.load(identifier)

    def load(self, identifier: UUID) -> Episode:
        with self._reader() as db:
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
        with self._writer() as db:
            current = db.execute("SELECT MAX(seq) FROM audit WHERE episode=?", (key,)).fetchone()
            if current[0] != episode.entries[-1].seq:
                raise StaleRevision("Cet épisode a progressé dans une autre session.")
            at = datetime.now(UTC)
            seq = append_audit(db, key, at, event, canonical(detail))
            entry = Entry(seq, at.isoformat(), event, detail)
        return Episode(episode.id, episode.mission, (*episode.entries, entry))
