"""Fail-closed ledger for one synthetic computer-use action per archived episode."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

MODEL = "Qwen/Qwen3.5-27B"
ACTION = "request_cleaning_priority"
LEASE = timedelta(seconds=90)
TERMINAL = ("verified", "observed")


class Refused(ValueError):
    """Safe public failure without model or patient payloads."""


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def moment(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise Refused("Horodatage sans fuseau.")
    return parsed.astimezone(UTC)


def command(archive: dict[str, Any], site: str) -> dict[str, str] | None:
    """Derive the action only from the immutable server archive, never from Qwen."""
    plan = archive.get("shift_plan") or {}
    arm: dict[str, Any] = next(
        (row for row in archive.get("plans", ()) if row.get("id") == "shift-change"),
        {},
    )
    priority = arm.get("cleaning_priority") or {}
    unit = plan.get("alternative_unit_id")
    live_record = plan.get("live_record") or {}
    if not (
        archive.get("hospital_id") == site
        and site.startswith("cu-demo-")
        and all(
            isinstance(archive.get(field), str) and archive.get(field)
            for field in ("forecast_id", "bundle_id", "input_sha256")
        )
        and archive.get("mode") == "live"
        and archive.get("recommendation_status") == "ready"
        and archive.get("selected_plan") == "shift-change"
        and plan.get("status") == "change_supported"
        and live_record.get("id")
        and plan.get("nominal", {}).get("supports_change") is True
        and arm.get("available_to_recommend") is True
        and arm.get("executable_at_issue") is True
        and {plan.get("planned_unit_id"), unit} == {"U0", "U1"}
        and priority.get("unit_id") == unit
        and moment(archive["issued_at"]) < moment(plan["start_at"]) < moment(plan["end_at"])
    ):
        return None
    return {
        "episode": str(archive["forecast_id"]),
        "bundle": str(archive["bundle_id"]),
        "input": str(archive["input_sha256"]),
        "window": str(live_record["id"]),
        "issued_at": str(archive["issued_at"]),
        "site": site,
        "action": ACTION,
        "from_unit": str(plan["planned_unit_id"]),
        "unit": str(unit),
        "start": str(plan["start_at"]),
        "end": str(plan["end_at"]),
        "model": MODEL,
    }


class Ledger:
    def __init__(self, path: Path, clock: Callable[[], datetime]):
        self.path = path
        self.clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS exercises(
                    key TEXT PRIMARY KEY, anchor TEXT NOT NULL, episode TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS tasks(
                    episode TEXT PRIMARY KEY, intent TEXT NOT NULL, phase TEXT NOT NULL,
                    token TEXT, lease_until TEXT, reason TEXT);
                CREATE TABLE IF NOT EXISTS desk_orders(
                    episode TEXT PRIMARY KEY, receipt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit(
                    seq INTEGER PRIMARY KEY, episode TEXT NOT NULL, at TEXT NOT NULL,
                    event TEXT NOT NULL, detail TEXT NOT NULL);
            """)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def event(self, db: sqlite3.Connection, episode: str, name: str, detail: str = "") -> None:
        db.execute(
            "INSERT INTO audit(episode,at,event,detail) VALUES(?,?,?,?)",
            (episode, self.clock().isoformat(), name, detail),
        )

    def exercise(self, key: UUID) -> tuple[datetime, str | None]:
        with self.tx() as db:
            db.execute(
                "INSERT OR IGNORE INTO exercises(key,anchor) VALUES(?,?)",
                (str(key), self.clock().isoformat()),
            )
            row = db.execute(
                "SELECT anchor,episode FROM exercises WHERE key=?", (str(key),)
            ).fetchone()
            assert row is not None
            return moment(str(row["anchor"])), row["episode"]

    def publish(self, key: UUID, archive: dict[str, Any]) -> dict[str, Any]:
        episode = str(archive.get("forecast_id", ""))
        if not episode:
            raise Refused("Archive sans identifiant de prévision.")
        intent = command(archive, f"cu-demo-{key}")
        with self.tx() as db:
            exercise = db.execute(
                "SELECT episode FROM exercises WHERE key=?", (str(key),)
            ).fetchone()
            if exercise is None or exercise["episode"] not in (None, episode):
                raise Refused("Épisode différent de l’exercice créé sur ce poste.")
            if exercise["episode"] is None:
                db.execute("UPDATE exercises SET episode=? WHERE key=?", (episode, str(key)))
                phase = "proposed" if intent else "withheld"
                db.execute(
                    "INSERT INTO tasks VALUES(?,?,?,NULL,NULL,NULL)",
                    (episode, canonical(intent), phase),
                )
                self.event(db, episode, phase, digest(intent))
        return self.view(episode)

    @staticmethod
    def task(db: sqlite3.Connection, episode: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE episode=?", (episode,)).fetchone()
        if row is None:
            raise Refused("Épisode inconnu du bac à sable.")
        return cast(sqlite3.Row, row)

    @staticmethod
    def order(db: sqlite3.Connection, episode: str) -> dict[str, str] | None:
        row = db.execute("SELECT receipt FROM desk_orders WHERE episode=?", (episode,)).fetchone()
        return cast(dict[str, str], json.loads(row[0])) if row else None

    def timely(self, intent: dict[str, str]) -> bool:
        return moment(intent["issued_at"]) <= self.clock() < moment(intent["start"])

    def view(self, episode: str) -> dict[str, Any]:
        with self.tx() as db:
            row = self.task(db, episode)
            intent = json.loads(row["intent"])
            receipt = self.order(db, episode)
            active = bool(row["token"] and self.clock() < moment(str(row["lease_until"])))
            return {
                "episode": episode,
                "intent": intent,
                "digest": digest(intent),
                "phase": row["phase"],
                "reason": row["reason"],
                "can_approve": bool(
                    intent
                    and not active
                    and row["phase"] in ("proposed", "review")
                    and (receipt or self.timely(intent))
                ),
                "receipt": receipt,
                "events": [
                    dict(event)
                    for event in db.execute(
                        "SELECT seq,at,event,detail FROM audit WHERE episode=? ORDER BY seq",
                        (episode,),
                    )
                ],
            }

    def approve(self, episode: str, approved_digest: str) -> dict[str, Any]:
        with self.tx() as db:
            row = self.task(db, episode)
            intent = json.loads(row["intent"])
            if not intent or not secrets.compare_digest(digest(intent), approved_digest):
                raise Refused("La proposition approuvée ne correspond pas à cette archive.")
            if row["phase"] not in ("approved", "running", *TERMINAL):
                if row["phase"] not in ("proposed", "review"):
                    raise Refused("Cette proposition ne peut pas être approuvée.")
                if self.order(db, episode) is None and not self.timely(intent):
                    raise Refused("Le créneau ne permet plus une écriture.")
                db.execute(
                    "UPDATE tasks SET phase='approved',token=NULL,lease_until=NULL,reason=NULL "
                    "WHERE episode=?",
                    (episode,),
                )
                self.event(db, episode, "human_approved", approved_digest)
        return self.view(episode)

    def approved(self) -> list[str]:
        with self.tx() as db:
            return [
                str(row[0])
                for row in db.execute(
                    "SELECT episode FROM tasks WHERE phase='approved' ORDER BY episode"
                )
            ]

    def claim(self, episode: str) -> str | None:
        with self.tx() as db:
            row = self.task(db, episode)
            if row["phase"] in TERMINAL:
                return None
            now = self.clock()
            if row["token"] and now < moment(str(row["lease_until"])):
                return None
            if row["phase"] != "approved":
                raise Refused("Une approbation humaine explicite est requise.")
            intent = json.loads(row["intent"])
            already_written = self.order(db, episode) is not None
            if not already_written and not self.timely(intent):
                raise Refused("Le créneau ne permet plus une écriture.")
            token = secrets.token_hex(32)
            db.execute(
                "UPDATE tasks SET phase='running',token=?,lease_until=?,reason=NULL "
                "WHERE episode=?",
                (token, (now + LEASE).isoformat(), episode),
            )
            self.event(
                db,
                episode,
                "readback_requested" if already_written else "worker_claimed",
                digest(intent),
            )
            return token

    def owner(self, db: sqlite3.Connection, episode: str, token: str) -> dict[str, str]:
        row = self.task(db, episode)
        valid = (
            row["phase"] == "running"
            and row["token"]
            and secrets.compare_digest(str(row["token"]), token)
            and self.clock() < moment(str(row["lease_until"]))
        )
        if not valid:
            raise Refused("Autorisation absente ou expirée.")
        return cast(dict[str, str], json.loads(row["intent"]))

    def desk_write(self, episode: str, token: str, unit: str) -> dict[str, str]:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            if unit != intent["unit"]:
                raise Refused("Le contrôle ne correspond pas à l’unité approuvée.")
            existing = self.order(db, episode)
            if existing is not None:
                return existing
            if not self.timely(intent):
                raise Refused("Créneau expiré avant le clic.")
            receipt = {
                **intent,
                "digest": digest(intent),
                "registered_at": self.clock().isoformat(),
            }
            db.execute("INSERT INTO desk_orders VALUES(?,?)", (episode, canonical(receipt)))
            self.event(db, episode, "desk_registered", receipt["digest"])
            return receipt

    def readback(self, episode: str, token: str) -> dict[str, str] | None:
        with self.tx() as db:
            self.owner(db, episode, token)
            return self.order(db, episode)

    def verify(self, episode: str, token: str, seen: dict[str, Any]) -> None:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            receipt = self.order(db, episode)
            if (
                not receipt
                or seen != receipt
                or seen.get("digest") != digest(intent)
                or not all(seen.get(key) == value for key, value in intent.items())
            ):
                raise Refused("Le reçu relu ne correspond pas à l’ordre approuvé.")
            db.execute(
                "UPDATE tasks SET phase='verified',token=NULL,lease_until=NULL WHERE episode=?",
                (episode,),
            )
            self.event(db, episode, "independent_readback", digest(seen))

    def hold(self, episode: str, token: str, reason: str) -> None:
        safe = reason[:160]
        with self.tx() as db:
            if db.execute(
                "UPDATE tasks SET phase='review',token=NULL,lease_until=NULL,reason=? "
                "WHERE episode=? AND token=?",
                (safe, episode, token),
            ).rowcount:
                self.event(db, episode, "human_review", safe)
