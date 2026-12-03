"""Private, read-only playback for the local synthetic desk. No raw model output."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import struct
from datetime import datetime, timedelta
from typing import Any

from services.cu_sandbox.workflows import TARGETS

RETENTION = timedelta(days=7)
MAX_STEPS = 64
MAX_IMAGE = 512 * 1024
SCHEMA = """
    CREATE TABLE IF NOT EXISTS cu_viewers(
        exercise TEXT PRIMARY KEY REFERENCES exercises(key),
        verifier TEXT NOT NULL, expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS cu_steps(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, episode TEXT NOT NULL REFERENCES tasks(episode),
        at TEXT NOT NULL, kind TEXT NOT NULL, target TEXT, px REAL, py REAL,
        png BLOB, image_ref INTEGER);
    CREATE INDEX IF NOT EXISTS cu_steps_episode ON cu_steps(episode,seq);
"""


class Invisible(LookupError):
    """Unknown, expired, wrong episode and wrong capability look identical."""


def register(db: sqlite3.Connection, exercise: str, secret: str, now: datetime) -> None:
    db.execute(
        "INSERT INTO cu_viewers VALUES(?,?,?)",
        (exercise, hashlib.sha256(secret.encode()).hexdigest(), int((now + RETENTION).timestamp())),
    )


def prune(db: sqlite3.Connection, now: datetime) -> None:
    expired = "SELECT exercise FROM cu_viewers WHERE expires<=?"
    db.execute(
        "DELETE FROM cu_steps WHERE episode IN "
        f"(SELECT episode FROM exercises WHERE key IN ({expired}))",
        (int(now.timestamp()),),
    )
    db.execute(f"DELETE FROM cu_operators WHERE exercise IN ({expired})", (int(now.timestamp()),))
    db.execute("DELETE FROM cu_viewers WHERE expires<=?", (int(now.timestamp()),))


def access(db: sqlite3.Connection, episode: str, secret: str, now: datetime) -> int:
    row = db.execute(
        "SELECT v.verifier,v.expires FROM cu_viewers v JOIN exercises e ON e.key=v.exercise "
        "WHERE e.episode=? AND v.expires>?",
        (episode, int(now.timestamp())),
    ).fetchone()
    if (
        not row
        or not re.fullmatch(r"[a-f0-9]{64}", secret)
        or not secrets.compare_digest(row["verifier"], hashlib.sha256(secret.encode()).hexdigest())
    ):
        raise Invisible
    return int(row["expires"])


def image_ok(png: bytes) -> bool:
    signature = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    if not 33 <= len(png) <= MAX_IMAGE or not png.startswith(signature):
        return False
    w, h = struct.unpack(">II", png[16:24])
    return 0 < int(w) <= 1280 and 0 < int(h) <= 1024


def append(
    db: sqlite3.Connection,
    now: datetime,
    episode: str,
    kind: str,
    *,
    target: str | None = None,
    png: bytes | None = None,
    point: tuple[float, float] | None = None,
    image_ref: int | None = None,
) -> int | None:
    if kind not in {
        "start",
        "resume",
        "navigate",
        "inspect",
        "click",
        "receipt",
        "verified",
        "review",
        "rejected",
    }:
        raise ValueError("Invalid playback step")
    if target is not None and target not in TARGETS:
        raise ValueError("Invalid playback control")
    if point is not None and not all(0 <= v <= 1 for v in point):
        raise ValueError("Invalid playback position")
    enabled = db.execute(
        "SELECT 1 FROM exercises e JOIN cu_viewers v ON v.exercise=e.key "
        "WHERE e.episode=? AND v.expires>?",
        (episode, int(now.timestamp())),
    ).fetchone()
    if not enabled:
        return None  # pre-player and expired exercises keep their original decision ledger
    n = db.execute("SELECT COUNT(*) FROM cu_steps WHERE episode=?", (episode,)).fetchone()[0]
    if n >= MAX_STEPS:
        return None  # bounded telemetry; never trigger a retry of an operational action
    if kind == "verified":
        last = db.execute(
            "SELECT seq FROM cu_steps WHERE episode=? AND kind='receipt' AND png IS NOT NULL "
            "ORDER BY seq DESC LIMIT 1",
            (episode,),
        ).fetchone()
        image_ref = int(last[0]) if last else None
    if (
        image_ref is not None
        and not db.execute(
            "SELECT 1 FROM cu_steps WHERE episode=? AND seq=? AND png IS NOT NULL",
            (episode, image_ref),
        ).fetchone()
    ):
        image_ref = None
    x, y = point if point is not None else (None, None)
    frame = png if png and image_ok(png) else None
    seq = db.execute(
        "INSERT INTO cu_steps(episode,at,kind,target,px,py,png,image_ref) VALUES(?,?,?,?,?,?,?,?)",
        (episode, now.isoformat(), kind, target, x, y, frame, image_ref),
    ).lastrowid
    return seq


def feed(
    db: sqlite3.Connection, episode: str, secret: str, now: datetime, after: int
) -> dict[str, Any]:
    expires = access(db, episode, secret, now)
    state = db.execute("SELECT phase,lease_until FROM tasks WHERE episode=?", (episode,)).fetchone()
    phase = str(state["phase"])
    if phase in ("running", "reading") and datetime.fromisoformat(state["lease_until"]) <= now:
        phase = "lease_expired"
    rows = db.execute(
        "SELECT seq,at,kind,target,px,py,CASE WHEN png IS NOT NULL THEN seq ELSE image_ref END "
        "AS frame FROM cu_steps WHERE episode=? AND seq>? ORDER BY seq",
        (episode, after),
    )
    n = db.execute("SELECT COUNT(*) FROM cu_steps WHERE episode=?", (episode,)).fetchone()[0]
    return {
        "episode": episode,
        "phase": phase,
        "expires_at": expires,
        "at_limit": n >= MAX_STEPS,
        "steps": [dict(row) for row in rows],
    }


def frame(db: sqlite3.Connection, episode: str, secret: str, now: datetime, seq: int) -> bytes:
    access(db, episode, secret, now)
    if not 0 < seq <= 2**53 - 1:
        raise Invisible
    row = db.execute(
        "SELECT png FROM cu_steps WHERE episode=? AND seq=? AND png IS NOT NULL",
        (episode, seq),
    ).fetchone()
    if not row:
        raise Invisible
    return bytes(row["png"])
