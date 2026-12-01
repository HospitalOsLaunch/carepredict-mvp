"""Revision of the live H4 reference stream that a desk order was approved against.

The H4 engine advances the revision inside the transaction that archives a live bulletin.
The desk reads the revision under the same database write lock until its own order commits,
so a bulletin published while an order is being written is ordered strictly before or after it.
Kept dependency-free: the desk and the worker do not install the H4 engine.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, Protocol

SCHEMA = """
CREATE TABLE IF NOT EXISTS scenario_reference_heads(
    key TEXT PRIMARY KEY, revision INTEGER NOT NULL, knowledge_at TEXT NOT NULL,
    content_sha TEXT NOT NULL, forecast_id TEXT NOT NULL, conflict INTEGER NOT NULL)
"""
# Fields that identify one delivery rather than what the bulletin says.
DELIVERY = ("forecast_id", "issued_at", "delivered_at", "recorded_at", "reference_revision")


class Head(NamedTuple):
    revision: int
    knowledge_at: str
    forecast_id: str
    content_sha: str
    conflict: bool


class Reference(Protocol):
    def head(self, key: str) -> Head | None: ...

    def pinned(self, key: str) -> AbstractContextManager[Head | None]: ...


def scope_of(bulletin: dict[str, Any]) -> dict[str, Any]:
    """Same decision: site, horizon, units, the flow readout the engine actually retained
    (not how the request phrased it) and, for a shift plan, its slot.

    Built from the archived bulletin so the engine, the desk and a rebuilt store agree.
    The handover the order relies on is fixed on the desk side by the exercise itself.
    """
    plan = bulletin.get("shift_plan") or {}
    slot = (
        {k: plan.get(k) for k in ("start_at", "end_at", "planned_unit_id", "alternative_unit_id")}
        if plan
        else None
    )
    return {
        "site": bulletin["hospital_id"],
        "horizon_hours": bulletin["horizon_hours"],
        "units": sorted(bulletin["unit_ids"]),
        "flow": bulletin["flow_readout"],
        "slot": slot,
    }


def key_of(value: dict[str, Any]) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def content_sha(bulletin: dict[str, Any]) -> str:
    content = {k: v for k, v in bulletin.items() if k not in DELIVERY}
    # Only the engine supplies this digest. Normalize the readout spelling, not the
    # other inputs, fitted bundle, predictions or feasibility at delivery. The raw
    # input SHA and the full archive SHA remain in the sealed audit evidence.
    if "reference_input_sha256" in content:
        content["input_sha256"] = content.pop("reference_input_sha256")
    return key_of(content)


def sealed(summary: dict[str, Any], bulletin: dict[str, Any]) -> dict[str, Any]:
    """Bind a sealed decision to the live revision and the content it was approved on.

    Archives issued before revisions existed keep their historical summary, so their
    evidence still replays unchanged; without a revision they never become writable.
    """
    if "reference_key" in bulletin:
        summary["reference"] = {
            "key": bulletin.get("reference_key"),
            "revision": bulletin.get("reference_revision"),
            "content_sha256": content_sha(bulletin),
        }
    return summary


def advance(
    db: sqlite3.Connection, key: str, knowledge_at: datetime, content: str, forecast_id: str
) -> int | None:
    """Call inside the write transaction that archives one live bulletin.

    Returns the bulletin's revision, or None for a late bulletin older than the current head.
    An identical resend keeps the revision. Two contradictory bulletins at the same instant
    leave the key in conflict: neither of them, nor a resend of either, authorises a write
    until a bulletin with a later information cutoff resolves it.
    """
    at = knowledge_at.isoformat()
    row = db.execute(
        "SELECT revision,knowledge_at,content_sha FROM scenario_reference_heads WHERE key=?",
        (key,),
    ).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO scenario_reference_heads VALUES(?,?,?,?,?,0)",
            (key, 1, at, content, forecast_id),
        )
        return 1
    revision, known, previous = int(row[0]), datetime.fromisoformat(row[1]), row[2]
    if knowledge_at < known:
        return None
    same_instant = knowledge_at == known
    if same_instant and content == previous:
        return revision
    db.execute(
        "UPDATE scenario_reference_heads SET revision=?,knowledge_at=?,content_sha=?,"
        "forecast_id=?,conflict=? WHERE key=?",
        # A later cutoff resolves a conflict; the same instant keeps (or enters) it.
        (revision + 1, at, content, forecast_id, int(same_instant), key),
    )
    return revision + 1


def initialize(db: sqlite3.Connection) -> None:
    """Run once at startup, serializing schema inspection with any other opener."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute(SCHEMA)
    if "conflict" not in {r[1] for r in db.execute("PRAGMA table_info(scenario_reference_heads)")}:
        # A v3 head cannot prove it was uncontested. Preserve its history and
        # require a strictly later cutoff before relying on this key for a write.
        db.execute(
            "ALTER TABLE scenario_reference_heads ADD COLUMN conflict INTEGER NOT NULL DEFAULT 1"
        )


def create(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as db, db:
        initialize(db)
    return path


def record(path: Path, bulletin: dict[str, Any]) -> dict[str, Any]:
    """Scope a live bulletin and advance its head in one write transaction.

    For fixtures and tools; the engine calls advance() inside its own issue transaction.
    """
    bulletin.update(reference_scope=None, reference_key=None, reference_revision=None)
    if bulletin.get("mode") != "live":
        return bulletin
    bulletin["reference_scope"] = scope_of(bulletin)
    bulletin["reference_key"] = key_of(bulletin["reference_scope"])
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        initialize(db)
        bulletin["reference_revision"] = advance(
            db,
            bulletin["reference_key"],
            datetime.fromisoformat(bulletin["knowledge_at"]),
            content_sha(bulletin),
            bulletin["forecast_id"],
        )
    return bulletin


class SqliteReference:
    """Reads the head from the H4 store; `pinned` holds its write lock until released."""

    def __init__(self, path: Path | Callable[[], Path], timeout: float = 5.0):
        self.path = path
        self.timeout = timeout

    def _connect(self) -> sqlite3.Connection:
        path = self.path() if callable(self.path) else self.path
        if not Path(path).is_file():
            raise sqlite3.OperationalError("H4 store unavailable")
        return sqlite3.connect(path, timeout=self.timeout)

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> Head | None:
        row = db.execute(
            "SELECT revision,knowledge_at,forecast_id,content_sha,conflict "
            "FROM scenario_reference_heads WHERE key=?",
            (key,),
        ).fetchone()
        return (
            Head(int(row[0]), str(row[1]), str(row[2]), str(row[3]), bool(row[4])) if row else None
        )

    def head(self, key: str) -> Head | None:
        with closing(self._connect()) as db:
            return self._read(db, key)

    @contextmanager
    def pinned(self, key: str) -> Iterator[Head | None]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield self._read(db, key)
            finally:
                db.rollback()


class Unavailable:
    """Desk routes registered without the H4 store: no H4 order is ever writable."""

    def head(self, key: str) -> Head | None:
        raise sqlite3.OperationalError("H4 store not configured")

    def pinned(self, key: str) -> AbstractContextManager[Head | None]:
        raise sqlite3.OperationalError("H4 store not configured")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
