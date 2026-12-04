"""Shared shadow cockpit history. One configured hospital per API instance."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hospitalos.hybrid.models import Action


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Person(Model):
    id: str = Field(min_length=1)
    name: str
    role: str


class Event(Model):
    at: AwareDatetime
    type: Literal[
        "proposed",
        "abstained",
        "validated",
        "refused",
        "done",
        "abandoned",
        "note",
        "expired",
        "superseded",
    ]
    by: Person | None
    reason: str | None = None
    note: str | None = None


class Record(Model):
    id: str = Field(min_length=1)
    planId: str
    unitId: str
    unitName: str
    situation: str
    stateAt: AwareDatetime
    proposedAt: AwareDatetime
    expiresAt: AwareDatetime
    action: Action | None
    title: str
    short: str
    rank: int = Field(ge=0)
    deltaRatio: float | None
    horizonEnd: str
    why: list[str]
    events: list[Event] = Field(min_length=1)


class Change(Model):
    hospital: str
    revision: int = Field(ge=0)
    requestId: UUID
    actor: Person
    put: list[Record]
    remove: list[str]


def require(ok: bool) -> None:
    if not ok:
        raise HTTPException(409, "Decision conflict. Reload the journal.")


def validate(old: Record | None, new: Record, actor: Person, now: datetime) -> None:
    events = new.events
    if old is None:
        first = events[0]
        require(
            first.by is None and first.type == ("abstained" if new.action is None else "proposed")
        )
        require(len(events) <= 2)
        if len(events) == 1:
            return
    else:
        require(old.model_dump(exclude={"events"}) == new.model_dump(exclude={"events"}))
        if old.events[:-1] == events:
            require(old.events[-1].by is not None and old.events[-1].by.id == actor.id)
            return
        require(events[:-1] == old.events)
    event = events[-1]
    state = next(e.type for e in reversed(events[:-1]) if e.type != "note")
    if event.type in ("expired", "superseded"):
        require(event.by is None and state == "proposed")
        if event.type == "expired":
            require(now >= new.expiresAt)
        return
    require(event.by == actor)
    if event.type == "note":
        require(bool(event.note and event.note.strip()))
    elif event.type in ("validated", "refused"):
        require(state == "proposed" and now < new.expiresAt)
    else:
        require(state == "validated" and event.type in ("done", "abandoned"))


def register_journal(
    app: FastAPI, path: Path, hospital: str, clock: Callable[[], datetime]
) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS decision_changes(
          hospital TEXT, revision INTEGER, request_id TEXT, received_at TEXT, payload TEXT,
          PRIMARY KEY(hospital,revision), UNIQUE(hospital,request_id));
        CREATE TABLE IF NOT EXISTS decision_current(
          hospital TEXT, id TEXT, payload TEXT, PRIMARY KEY(hospital,id));
        """)

    def version(db: sqlite3.Connection) -> int:
        return int(
            db.execute(
                "SELECT coalesce(max(revision),0) FROM decision_changes WHERE hospital=?",
                (hospital,),
            ).fetchone()[0]
        )

    def read(db: sqlite3.Connection) -> dict[str, object]:
        rows = db.execute(
            "SELECT payload FROM decision_current WHERE hospital=? ORDER BY id", (hospital,)
        )
        return {
            "hospital": hospital,
            "revision": version(db),
            "records": [json.loads(row[0]) for row in rows],
        }

    def identity(request: Request) -> dict[str, object]:
        person = getattr(request.state, "person", None)
        return (
            {"person": person.model_dump(), "canDecide": request.state.can_decide} if person else {}
        )

    @app.get("/hybrid/decisions")
    def snapshot(
        request: Request, response: Response, since: int | None = None
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN")
            if since == version(db):
                return {"hospital": hospital, "revision": since, **identity(request)}
            return {**read(db), **identity(request)}

    @app.post("/hybrid/decisions")
    def apply(change: Change, request: Request) -> dict[str, object]:
        person = getattr(request.state, "person", None)
        if person is not None:
            if change.actor != person:
                raise HTTPException(403, "Identité différente du compte connecté")
            change.actor = person
        require(change.hospital == hospital)
        ids = [r.id for r in change.put] + change.remove
        require(bool(ids) and len(ids) == len(set(ids)))
        payload = change.model_dump_json()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT payload FROM decision_changes WHERE hospital=? AND request_id=?",
                (hospital, str(change.requestId)),
            ).fetchone()
            if previous:
                require(previous[0] == payload)
                return {**read(db), **identity(request)}
            require(change.revision == version(db))
            now = clock()

            def current(key: str) -> Record | None:
                row = db.execute(
                    "SELECT payload FROM decision_current WHERE hospital=? AND id=?",
                    (hospital, key),
                ).fetchone()
                return Record.model_validate_json(row[0]) if row else None

            for record in change.put:
                validate(current(record.id), record, change.actor, now)
                db.execute(
                    "INSERT OR REPLACE INTO decision_current VALUES (?,?,?)",
                    (hospital, record.id, record.model_dump_json(exclude_unset=True)),
                )
            for key in change.remove:
                old = current(key)
                require(
                    old is not None
                    and old.rank > 0
                    and len(old.events) == 2
                    and old.events[-1].type == "validated"
                    and old.events[-1].by is not None
                    and old.events[-1].by.id == change.actor.id
                )
                db.execute(
                    "DELETE FROM decision_current WHERE hospital=? AND id=?", (hospital, key)
                )
            db.execute(
                "INSERT INTO decision_changes VALUES (?,?,?,?,?)",
                (
                    hospital,
                    change.revision + 1,
                    str(change.requestId),
                    datetime.now(UTC).isoformat(),
                    payload,
                ),
            )
            return {**read(db), **identity(request)}
