"""Immutable hourly forecast documents, retained across relaunches."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


class StaffingJournal:
    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, document: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS observations (id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO observations VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (document["observation_id"], json.dumps(document, ensure_ascii=False)),
            )

    def get(self, observation_id: str) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT body FROM observations WHERE id = ?", (observation_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None
