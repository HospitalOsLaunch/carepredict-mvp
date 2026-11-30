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

from services.cu_sandbox import replay
from services.cu_sandbox.workflows import CASES, CLEANING, expected_target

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
                CREATE TABLE IF NOT EXISTS cu_objects(
                    episode TEXT PRIMARY KEY REFERENCES tasks(episode), payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cu_operators(
                    exercise TEXT PRIMARY KEY REFERENCES exercises(key), verifier TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit(
                    seq INTEGER PRIMARY KEY, episode TEXT NOT NULL, at TEXT NOT NULL,
                    event TEXT NOT NULL, detail TEXT NOT NULL);
            """)
            db.executescript(replay.SCHEMA)
            replay.prune(db, self.clock())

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
        marker = {
            "worker_claimed": "start",
            "readback_requested": "resume",
            "human_review": "review",
            "lease_expired": "review",
            "independent_readback": "verified",
        }.get(name)
        if marker:
            replay.append(db, self.clock(), episode, marker)

    def exercise(
        self, key: UUID, *, viewer: str | None = None, operator: str | None = None
    ) -> tuple[datetime, str | None]:
        with self.tx() as db:
            replay.prune(db, self.clock())
            created = db.execute(
                "INSERT OR IGNORE INTO exercises(key,anchor) VALUES(?,?)",
                (str(key), self.clock().isoformat()),
            ).rowcount
            if created and viewer is not None:
                replay.register(db, str(key), viewer, self.clock())
                if operator is not None:
                    db.execute("INSERT INTO cu_operators VALUES(?,?)", (str(key), digest(operator)))
            row = db.execute(
                "SELECT anchor,episode FROM exercises WHERE key=?", (str(key),)
            ).fetchone()
            assert row is not None
            return moment(str(row["anchor"])), row["episode"]

    def operator_ok(self, secret: str, *, key: str = "", episode: str = "") -> bool:
        if not secret or len(secret) != 64:
            return False
        with self.reader() as db:
            row = db.execute(
                "SELECT o.verifier FROM cu_operators o JOIN exercises e ON e.key=o.exercise "
                "JOIN cu_viewers v ON v.exercise=o.exercise WHERE (e.key=? OR e.episode=?) "
                "AND v.expires>?",
                (key, episode, int(self.clock().timestamp())),
            ).fetchone()
            return bool(row and secrets.compare_digest(str(row["verifier"]), digest(secret)))

    @contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        # A spectator never takes a worker lease or writes a task, order or approval.
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db

    def record_step(
        self,
        episode: str,
        token: str,
        kind: str,
        *,
        target: str | None = None,
        png: bytes | None = None,
        point: tuple[float, float] | None = None,
        image_ref: int | None = None,
    ) -> int | None:
        with self.tx() as db:
            self.owner(db, episode, token)
            return replay.append(
                db,
                self.clock(),
                episode,
                kind,
                target=target,
                png=png,
                point=point,
                image_ref=image_ref,
            )

    def stage(self, key: UUID, action: str) -> dict[str, Any]:
        """Create a human-selected exercise, not a forecast-derived recommendation."""
        case = CASES.get(action)
        if case is None:
            raise Refused("Action non autorisée dans cet atelier.")
        episode = f"atelier-{key}"
        with self.tx() as db:
            ex = db.execute("SELECT * FROM exercises WHERE key=?", (str(key),)).fetchone()
            if ex is None or ex["episode"] not in (None, episode):
                raise Refused("Exercice incompatible.")
            if ex["episode"] is not None:
                if json.loads(self.task(db, episode)["intent"])["action"] != action:
                    raise Refused("Une autre action est déjà liée à cet exercice.")
            else:
                anchor = moment(ex["anchor"])
                intent = {
                    "episode": episode,
                    "site": f"cu-demo-{key}",
                    "action": action,
                    "bundle": "atelier-v1",
                    "model": MODEL,
                    "input": digest(case.before),
                    "output": digest(case.after),
                    "target": case.target,
                    "window": episode,
                    "issued_at": anchor.isoformat(),
                    "start": (anchor + timedelta(hours=1)).isoformat(),
                    "end": (anchor + timedelta(hours=5)).isoformat(),
                    "title": case.title,
                    "before_label": case.before_label,
                    "after_label": case.after_label,
                }
                db.execute("UPDATE exercises SET episode=? WHERE key=?", (episode, str(key)))
                db.execute(
                    "INSERT INTO tasks VALUES(?,?,'proposed',NULL,NULL,NULL)",
                    (episode, canonical(intent)),
                )
                db.execute("INSERT INTO cu_objects VALUES(?,?)", (episode, canonical(case.before)))
                self.event(db, episode, "proposed", digest(intent))
        return self.view(episode)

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
            expired = row["phase"] == "running" and not active
            phase = "review" if expired else row["phase"]
            reason = "Bail expiré : vérifier avant de reprendre." if expired else row["reason"]
            return {
                "episode": episode,
                "intent": intent,
                "digest": digest(intent),
                "phase": phase,
                "reason": reason,
                "can_approve": bool(
                    intent
                    and not active
                    and phase in ("proposed", "review")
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
            expired = row["phase"] == "running" and self.clock() >= moment(row["lease_until"])
            if expired or row["phase"] not in ("approved", "running", *TERMINAL):
                if not expired and row["phase"] not in ("proposed", "review"):
                    raise Refused("Cette proposition ne peut pas être approuvée.")
                if self.order(db, episode) is None and not self.timely(intent):
                    raise Refused("Le créneau ne permet plus une écriture.")
                if expired:
                    self.event(db, episode, "lease_expired")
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
        return self.apply(episode, token, f"priority-{unit}")

    def apply(self, episode: str, token: str, target: str) -> dict[str, str]:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            if target != expected_target(intent):
                raise Refused("Le contrôle ne correspond pas à l’action approuvée.")
            existing = self.order(db, episode)
            if existing is not None:
                return existing
            if not self.timely(intent):
                raise Refused("Créneau expiré avant le clic.")
            if intent["action"] != CLEANING:
                case = CASES[intent["action"]]
                if digest(case.before) != intent["input"] or digest(case.after) != intent["output"]:
                    raise Refused("Le contrat a changé depuis l’approbation.")
                changed = db.execute(
                    "UPDATE cu_objects SET payload=? WHERE episode=? AND payload=?",
                    (canonical(case.after), episode, canonical(case.before)),
                ).rowcount
                if changed != 1:
                    raise Refused("État du poste périmé : aucune écriture.")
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
            intent = self.owner(db, episode, token)
            receipt = self.order(db, episode)
            if receipt:
                self.check_object(db, episode, intent)
            return receipt

    @staticmethod
    def check_object(db: sqlite3.Connection, episode: str, intent: dict[str, str]) -> None:
        if intent["action"] != CLEANING:
            row = db.execute(
                "SELECT payload FROM cu_objects WHERE episode=?", (episode,)
            ).fetchone()
            if not row or digest(json.loads(row["payload"])) != intent["output"]:
                raise Refused("La fiche relue ne correspond pas à l’état attendu.")

    def verify(self, episode: str, token: str, seen: dict[str, Any]) -> None:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            receipt = self.order(db, episode)
            self.check_object(db, episode, intent)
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
