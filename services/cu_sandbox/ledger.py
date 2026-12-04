"""Fail-closed ledger for one synthetic computer-use action per archived episode."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from services.cu_sandbox import decisions, h4, pressure, replay
from services.cu_sandbox.decisions import canonical as canonical
from services.cu_sandbox.decisions import digest as digest
from services.cu_sandbox.reference import Head, Reference
from services.cu_sandbox.workflows import CASES, CLEANING, MODEL, expected_target

LEASE = timedelta(seconds=90)
TERMINAL = ("verified", "observed", "closed_uncertain")
SUPERSEDED = "Bulletin H4 opérationnel plus récent : ordre suspendu, nouvelle proposition requise."
CONFLICT = "Bulletins H4 opérationnels contradictoires au même instant : revue requise."
UNAVAILABLE = "Bulletin H4 de référence indisponible : aucune écriture."


class Refused(ValueError):
    """Safe public failure without model or patient payloads."""


class ReferenceBusy(Refused):
    """Temporary contention for the reference store."""


class LeaseLost(Refused):
    """The worker lease ended while the desk waited: nothing written, the order is not judged."""


def moment(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise Refused("Horodatage sans fuseau.")
    return parsed.astimezone(UTC)


AUDIT_TABLE = """CREATE TABLE IF NOT EXISTS audit(
    seq INTEGER PRIMARY KEY, episode TEXT NOT NULL, at TEXT NOT NULL,
    event TEXT NOT NULL, detail TEXT NOT NULL)"""


@contextmanager
def audit_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        yield db


def append_audit(db: sqlite3.Connection, episode: str, at: datetime, name: str, detail: str) -> int:
    seq = db.execute(
        "INSERT INTO audit(episode,at,event,detail) VALUES(?,?,?,?)",
        (episode, at.isoformat(), name, detail),
    ).lastrowid
    assert seq is not None
    return seq


class Ledger:
    def __init__(
        self, path: Path, clock: Callable[[], datetime], reference: Reference | None = None
    ):
        self.path = path
        self.clock = clock
        # Without the H4 store this ledger can queue and read back, never write an H4 order.
        self.reference = reference
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as db:
            db.executescript(f"""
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
                {AUDIT_TABLE};
                CREATE TABLE IF NOT EXISTS cu_dispatch_proofs(
                    dispatch_seq INTEGER PRIMARY KEY REFERENCES audit(seq),
                    lease_hash TEXT NOT NULL UNIQUE,
                    no_write_seq INTEGER UNIQUE REFERENCES audit(seq));
                CREATE TABLE IF NOT EXISTS cu_evidence(
                    episode TEXT PRIMARY KEY, sha TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cu_snapshots(
                    seq INTEGER PRIMARY KEY, episode TEXT NOT NULL, effective TEXT NOT NULL,
                    recorded TEXT NOT NULL, body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS cu_snapshot_asof
                    ON cu_snapshots(episode,effective,recorded,seq);
                CREATE TABLE IF NOT EXISTS cu_results(
                    seq INTEGER PRIMARY KEY, episode TEXT NOT NULL, at TEXT NOT NULL,
                    status TEXT NOT NULL, stage TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS cu_audit_episode ON audit(episode,seq);
                CREATE INDEX IF NOT EXISTS cu_audit_event ON audit(episode,event,seq);
                CREATE INDEX IF NOT EXISTS cu_result_episode ON cu_results(episode,seq);
                CREATE INDEX IF NOT EXISTS cu_lease_queue ON tasks(phase,lease_until);
            """)
            db.executescript(replay.SCHEMA)
            replay.prune(db, self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with audit_transaction(self.path) as db:
            yield db

    def event(self, db: sqlite3.Connection, episode: str, name: str, detail: str = "") -> int:
        seq = append_audit(db, episode, self.clock(), name, detail)
        marker = {
            "worker_claimed": "start",
            "readback_requested": "resume",
            "human_review": "review",
            "lease_expired": "review",
            "desk_rejected": "rejected",
            "independent_readback": "verified",
        }.get(name)
        if marker:
            replay.append(db, self.clock(), episode, marker)
        return seq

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

    @staticmethod
    def snapshot(db: sqlite3.Connection, episode: str, as_of: datetime) -> dict[str, Any] | None:
        # All timestamps are server-normalised UTC; both clocks must be visible.
        at = as_of.astimezone(UTC).isoformat()
        row = db.execute(
            "SELECT effective,recorded,body FROM cu_snapshots WHERE episode=? "
            "AND effective<=? AND recorded<=? "
            "ORDER BY effective DESC,recorded DESC,seq DESC LIMIT 1",
            (episode, at, at),
        ).fetchone()
        return (
            {
                "effective_at": row["effective"],
                "recorded_at": row["recorded"],
                "state": json.loads(row["body"]),
            }
            if row
            else None
        )

    def store_decision(
        self,
        db: sqlite3.Connection,
        key: UUID,
        episode: str,
        evidence: dict[str, Any],
        intent: dict[str, str] | None,
    ) -> None:
        evidence["command_spec_sha256"] = digest(intent) if intent else None
        seal = digest(evidence)
        db.execute("INSERT INTO cu_evidence VALUES(?,?,?)", (episode, seal, canonical(evidence)))
        if intent:
            intent.update(decision_sha256=seal, arm=evidence["selected"])
        phase = "proposed" if intent else "withheld"
        db.execute("UPDATE exercises SET episode=? WHERE key=?", (episode, str(key)))
        db.execute(
            "INSERT INTO tasks VALUES(?,?,?,NULL,NULL,NULL)", (episode, canonical(intent), phase)
        )
        self.event(db, episode, phase, digest(intent) if intent else seal)

    @staticmethod
    def evidence(db: sqlite3.Connection, episode: str) -> dict[str, Any] | None:
        row = db.execute("SELECT sha,body FROM cu_evidence WHERE episode=?", (episode,)).fetchone()
        if not row:
            return None
        body = json.loads(row["body"])
        if not isinstance(body, dict) or digest(body) != row["sha"]:
            raise Refused("Preuve de décision incohérente ; aucune écriture.")
        return body

    def analyse(self, key: UUID, situation: str) -> dict[str, Any]:
        if situation not in decisions.SITUATIONS:
            raise Refused("Situation inconnue de cet atelier.")
        episode = f"atelier-{key}"
        site = f"cu-demo-{key}"
        with self.tx() as db:
            ex = db.execute("SELECT * FROM exercises WHERE key=?", (str(key),)).fetchone()
            if ex is None or ex["episode"] not in (None, episode):
                raise Refused("Exercice incompatible.")
            if ex["episode"] is not None:
                saved = self.evidence(db, episode)
                if not saved or saved["situation"] != situation:
                    raise Refused("Une autre situation est déjà figée pour cet exercice.")
            else:
                anchor = moment(ex["anchor"])
                effective, recorded, state = decisions.fixture(situation, anchor)
                db.execute(
                    "INSERT INTO cu_snapshots(episode,effective,recorded,body) VALUES(?,?,?,?)",
                    (episode, effective.isoformat(), recorded.isoformat(), canonical(state)),
                )
                as_of = self.clock()
                event = self.snapshot(db, episode, as_of)
                report = decisions.compare(situation, episode, site, as_of, event)
                action = report["selected"]
                intent = None
                if action and event:
                    case = CASES[action]
                    before = event["state"]["objects"][action]
                    winner = next(a for a in report["arms"] if a["id"] == action)
                    after = winner["object_after"]
                    intent = {
                        "episode": episode,
                        "site": site,
                        "action": action,
                        "bundle": decisions.VERSION,
                        "model": MODEL,
                        "input": digest(before),
                        "output": digest(after),
                        "target": case.target,
                        "window": episode,
                        "issued_at": as_of.isoformat(),
                        "start": (anchor + timedelta(hours=1)).isoformat(),
                        "end": (anchor + timedelta(hours=5)).isoformat(),
                        "title": case.title,
                        "before_label": case.before_label,
                        "after_label": case.after_label,
                    }
                self.store_decision(db, key, episode, report, intent)
                if intent:
                    db.execute("INSERT INTO cu_objects VALUES(?,?)", (episode, canonical(before)))
        return self.view(episode)

    def observe_context(
        self, key: UUID, effective: datetime, facts: pressure.Facts
    ) -> dict[str, str]:
        episode = f"point-{key}"
        if effective.tzinfo is None:
            raise Refused("La relève doit être horodatée avec un fuseau.")
        effective = effective.astimezone(UTC)
        body = canonical(pressure.freeze(facts))
        with self.tx() as db:
            ex = db.execute("SELECT * FROM exercises WHERE key=?", (str(key),)).fetchone()
            if not ex or ex["episode"] not in (None, episode):
                raise Refused("Exercice incompatible.")
            previous = db.execute(
                "SELECT * FROM cu_snapshots WHERE episode=? ORDER BY seq DESC LIMIT 1", (episode,)
            ).fetchone()
            if previous and (previous["effective"], previous["body"]) == (
                effective.isoformat(),
                body,
            ):
                return {
                    "recorded_at": previous["recorded"],
                    "state_sha256": digest(json.loads(body)),
                }
            now = self.clock()
            if not timedelta(0) <= now - effective < decisions.MAX_AGE:
                raise Refused("La relève est future ou périmée.")
            if previous and effective < moment(previous["effective"]):
                raise Refused("Cette relève précède la dernière observation.")
            db.execute(
                "INSERT INTO cu_snapshots(episode,effective,recorded,body) VALUES(?,?,?,?)",
                (episode, effective.isoformat(), now.isoformat(), body),
            )
            return {"recorded_at": now.isoformat(), "state_sha256": digest(json.loads(body))}

    def recommend(self, key: UUID, archive: dict[str, Any]) -> dict[str, Any]:
        episode, site = f"point-{key}", f"cu-demo-{key}"
        if archive.get("hospital_id") != site:
            raise Refused("L’archive appartient à un autre site.")
        with self.tx() as db:
            ex = db.execute("SELECT * FROM exercises WHERE key=?", (str(key),)).fetchone()
            if not ex or ex["episode"] not in (None, episode):
                raise Refused("Exercice incompatible.")
            saved = self.evidence(db, episode)
            if saved:
                if saved["forecast"]["archive_sha256"] != digest(archive):
                    raise Refused("Une autre prévision est déjà figée pour cette relève.")
            else:
                now = self.clock()
                try:
                    cutoff = h4.stamp(archive.get("knowledge_at"))
                    source = self.snapshot(db, episode, cutoff)
                    if source != self.snapshot(db, episode, now):
                        raise Refused("Relève modifiée après la prévision : refaire la prévision.")
                    report = pressure.compare(archive, site, episode, now, source)
                except (ValueError, TypeError, KeyError) as exc:
                    raise Refused(str(exc)) from exc
                intent = None
                action = report["selected"]
                if action and source:
                    case = CASES[action]
                    before = source["state"]["objects"][action]
                    arm = next(a for a in report["arms"] if a["id"] == action)
                    deadline = min(
                        moment(report["forecast"]["census_valid_until"]),
                        moment(source["effective_at"]) + decisions.MAX_AGE,
                        moment(report["forecast"]["peaks"][arm["resource"]]["at"]),
                    )
                    intent = {
                        "episode": episode,
                        "site": site,
                        "action": action,
                        "model": MODEL,
                        "forecast_id": archive["forecast_id"],
                        "bundle": archive["bundle_id"],
                        "forecast_input": archive["input_sha256"],
                        "input": digest(before),
                        "output": digest(arm["object_after"]),
                        "target": case.target,
                        "window": episode,
                        "issued_at": now.isoformat(),
                        "start": deadline.isoformat(),
                        "write_before": deadline.isoformat(),
                        "end": archive["target_times"][-1],
                        "title": case.title,
                        "before_label": case.before_label,
                        "after_label": case.after_label,
                    }
                self.store_decision(db, key, episode, report, intent)
                if intent:
                    db.execute("INSERT INTO cu_objects VALUES(?,?)", (episode, canonical(before)))
        return self.view(episode)

    def publish(self, key: UUID, archive: dict[str, Any]) -> dict[str, Any]:
        episode = str(archive.get("forecast_id", ""))
        if not episode:
            raise Refused("Archive sans identifiant de prévision.")
        # Never disclose a foreign archive or seal it as evidence for this exercise.
        site = f"cu-demo-{key}"
        if archive.get("hospital_id") != site:
            raise Refused("L’archive appartient à un autre site.")
        report, intent = h4.h4_comparison(archive, site)
        with self.tx() as db:
            ex = db.execute("SELECT episode FROM exercises WHERE key=?", (str(key),)).fetchone()
            if ex is None or ex["episode"] not in (None, episode):
                raise Refused("Épisode différent de l’exercice créé sur ce poste.")
            if ex["episode"] is None:
                if intent and (
                    moment(archive["delivered_at"]) > self.clock() or not self.timely(intent)
                ):
                    raise Refused("Archive H4 future ou créneau périmé ; refaire la prévision.")
                self.store_decision(db, key, episode, report, intent)
            else:
                saved = self.evidence(db, episode)
                report["command_spec_sha256"] = digest(intent) if intent else None
                if not saved or digest(report) != digest(saved):
                    raise Refused("L’archive ne correspond plus à la décision figée.")
        return self.view(episode)

    def guard(
        self,
        db: sqlite3.Connection,
        episode: str,
        intent: dict[str, str],
        *,
        check_current: bool = True,
        fence: ExitStack | None = None,
        queue: bool = False,
    ) -> dict[str, Any]:
        report = self.evidence(db, episode)
        if not (
            report
            and report["episode"] == episode
            and report["site"] == intent.get("site")
            and report["selected"]
            and report["selected"] == intent.get("arm")
            and report["target"] == expected_target(intent)
            and report["command_spec_sha256"]
            == digest({k: v for k, v in intent.items() if k not in ("arm", "decision_sha256")})
            and digest(report) == intent.get("decision_sha256")
        ):
            raise Refused("Décision non liée à une comparaison vérifiable ; refaire l’analyse.")
        self.check_reference(report, fence, queue=queue)
        if intent["action"] != CLEANING:
            if (
                report["engine"] not in (decisions.VERSION, pressure.VERSION)
                or report["selected"] != intent["action"]
            ):
                raise Refused("Politique de simulation modifiée ; refaire l’analyse.")
            if check_current:
                current = self.snapshot(db, episode, self.clock())
                if (
                    not current
                    or current != report["source"]
                    or self.clock() - moment(current["effective_at"]) >= decisions.MAX_AGE
                ):
                    raise Refused("État source modifié ou périmé ; refaire l’analyse.")
                obj = db.execute(
                    "SELECT payload FROM cu_objects WHERE episode=?", (episode,)
                ).fetchone()
                if not obj or digest(json.loads(obj["payload"])) != intent["input"]:
                    raise Refused("État du poste périmé : aucune écriture.")
        elif report["engine"] != h4.VERSION or intent["arm"] != "shift-change":
            raise Refused("Le bras H4 approuvé ne correspond pas.")
        return report

    def check_reference(
        self, report: dict[str, Any], fence: ExitStack | None, *, queue: bool = False
    ) -> None:
        """An H4 order stays writable only while its bulletin is the current live revision.

        With a fence, the H4 store stays write-locked until the desk transaction commits:
        a bulletin published meanwhile is ordered after the order, never in between.
        Only the claim queue may skip the check (queue=True); approval, display and writing
        belong to the service that holds the H4 store.
        """
        if report["engine"] == pressure.VERSION:
            ref, cutoff = report["forecast"].get("reference"), report["forecast"]["knowledge_at"]
        elif report["engine"] == h4.VERSION:
            ref, cutoff = report["source"].get("reference"), report["as_of"]
        else:
            return
        if not (
            isinstance(ref, dict)
            and isinstance(ref.get("key"), str)
            and type(ref.get("revision")) is int
            and ref["revision"] >= 1
            and isinstance(ref.get("content_sha256"), str)
        ):
            raise Refused("Bulletin H4 hors flux opérationnel de référence : aucune écriture.")
        if self.reference is None:
            if queue and fence is None:
                return  # The claim queue defers to the desk, which has the H4 store.
            raise Refused("Service de référence H4 absent : ni approbation ni première écriture.")
        try:
            head: Head | None = (
                fence.enter_context(self.reference.pinned(ref["key"]))
                if fence is not None
                else self.reference.head(ref["key"])
            )
        except (OSError, sqlite3.Error) as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise ReferenceBusy(
                    "Bulletin H4 occupé. Actualisez puis approuvez à nouveau après vérification."
                ) from exc
            raise Refused(UNAVAILABLE) from exc
        if head is None or head.revision < ref["revision"]:
            raise Refused(UNAVAILABLE)
        if head.conflict and moment(head.knowledge_at) == moment(cutoff):
            raise Refused(CONFLICT)
        if head.revision != ref["revision"]:
            raise Refused(SUPERSEDED)
        if head.content_sha != ref["content_sha256"]:
            # Same key and number, other content: the H4 store was rebuilt or diverged.
            raise Refused("Révision H4 attribuée à un autre bulletin : aucune écriture.")

    def reference_check(self, episode: str, token: str) -> dict[str, str]:
        """The worker asks before its first click; the desk still has the last word."""
        with self.reader() as db:
            intent = self.owner(db, episode, token)
            if self.order(db, episode) is None:
                self.check_write_attempt(db, episode, token)
                if self.reference is None or not self.timely(intent):
                    raise Refused(UNAVAILABLE)
                self.guard(db, episode, intent)
            return {"status": "current"}

    def replay_comparison(
        self,
        episode: str,
        lookup: Callable[[str], dict[str, Any] | None],
        *,
        viewer: str | None = None,
    ) -> dict[str, str]:
        """No lease, no approval, no write. H4 checks its archive, not a new Monte Carlo run."""
        with self.reader() as db:
            if viewer is not None:
                replay.access(db, episode, viewer, self.clock())
            saved = self.evidence(db, episode)
            if not saved:
                raise Refused("Aucune preuve scellée à vérifier.")
            if saved["engine"] == decisions.VERSION:
                at = moment(saved["as_of"])
                result = decisions.compare(
                    saved["situation"], episode, saved["site"], at, self.snapshot(db, episode, at)
                )
                mode = "desk_recomputed"
            elif saved["engine"] == pressure.VERSION:
                archive = lookup(saved["forecast"]["id"])
                if not archive:
                    raise Refused("Archive H4 d’origine indisponible.")
                try:
                    result = pressure.compare(
                        archive, saved["site"], episode, moment(saved["as_of"]), saved["source"]
                    )
                except (ValueError, KeyError, TypeError) as exc:
                    raise Refused("Impossible de rejouer cette comparaison.") from exc
                mode = "h4_multidomain_recomputed"
            elif saved["engine"] == h4.VERSION:
                archive = lookup(episode)
                if not archive or archive.get("hospital_id") != saved["site"]:
                    raise Refused("Archive H4 d’origine indisponible.")
                result, _ = h4.h4_comparison(archive, saved["site"])
                mode = "h4_archive_matched"
            else:
                raise Refused("Ancienne politique : consultation de la preuve archivée uniquement.")
            intent = json.loads(self.task(db, episode)["intent"])
            result["command_spec_sha256"] = (
                digest({k: v for k, v in intent.items() if k not in ("arm", "decision_sha256")})
                if intent
                else None
            )
            if digest(result) != digest(saved) or (
                intent and intent.get("decision_sha256") != digest(saved)
            ):
                raise Refused("La comparaison relue ne correspond pas à la preuve figée.")
            return {"mode": mode, "decision_sha256": digest(saved)}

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
        return (
            moment(intent["issued_at"])
            <= self.clock()
            < moment(intent.get("write_before", intent["start"]))
        )

    def result(
        self, db: sqlite3.Connection, episode: str, status: str, stage: str, detail: str
    ) -> None:
        db.execute(
            "INSERT INTO cu_results(episode,at,status,stage,detail) VALUES(?,?,?,?,?)",
            (episode, self.clock().isoformat(), status, stage, detail),
        )

    @staticmethod
    def ambiguous(db: sqlite3.Connection, episode: str, *, active_token: str | None = None) -> bool:
        # Inside the current write only, its own in-flight dispatch is expected.
        # A legacy dispatch has no lease hash; it must never match by episode alone.
        return bool(
            db.execute(
                "SELECT 1 FROM audit a LEFT JOIN cu_dispatch_proofs p ON p.dispatch_seq=a.seq "
                "WHERE a.episode=? AND a.event='submit_dispatched' AND p.no_write_seq IS NULL "
                "AND (p.lease_hash IS NULL OR p.lease_hash IS NOT ?) "
                "UNION ALL SELECT 1 FROM audit WHERE episode=? "
                "AND event IN ('desk_registered','readback_requested','readback_queued') "
                "UNION ALL SELECT 1 FROM cu_results WHERE episode=? "
                "AND status IN ('indeterminate','unverified_write') LIMIT 1",
                (
                    episode,
                    digest(active_token) if active_token is not None else None,
                    episode,
                    episode,
                ),
            ).fetchone()
        )

    def check_write_attempt(self, db: sqlite3.Connection, episode: str, token: str) -> None:
        """Only for a missing receipt; never reinterpret an uncertain send as a first write."""
        if self.task(db, episode)["phase"] == "reading":
            raise Refused("Reçu absent : ce bail ne peut que relire.")
        if self.ambiguous(db, episode, active_token=token):
            raise Refused("Envoi incertain : aucune nouvelle écriture.")

    def submitting(self, episode: str, token: str) -> None:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            if self.order(db, episode) is not None or self.task(db, episode)["phase"] == "reading":
                raise Refused("Un bail de relecture ne peut pas envoyer de commande.")
            self.guard(db, episode, intent, queue=True)
            self.check_approval(db, episode, intent)
            if self.ambiguous(db, episode) or not self.timely(intent):
                raise Refused("Nouvel envoi refusé : vérifier le poste.")
            seq = self.event(db, episode, "submit_dispatched", digest(intent))
            db.execute(
                "INSERT INTO cu_dispatch_proofs(dispatch_seq,lease_hash) VALUES(?,?)",
                (seq, digest(token)),
            )

    def view(self, episode: str, *, viewer: str | None = None) -> dict[str, Any]:
        with self.reader() as db:
            if viewer is not None:
                replay.access(db, episode, viewer, self.clock())
            row = self.task(db, episode)
            intent = json.loads(row["intent"])
            receipt = self.order(db, episode)
            active = bool(row["token"] and self.clock() < moment(str(row["lease_until"])))
            expired = row["phase"] in ("running", "reading") and not active
            phase = "review" if expired else row["phase"]
            reason = "Bail expiré : vérifier avant de reprendre." if expired else row["reason"]
            report = self.evidence(db, episode)
            uncertain = False
            actionable = False
            if intent and not active and phase in ("proposed", "review"):
                try:
                    if receipt is not None:
                        self.check_readback(db, episode, intent, receipt)
                    else:
                        if self.ambiguous(db, episode):
                            uncertain = phase == "review"
                            raise Refused("Envoi incertain : vérifier le poste ; ne pas recliquer.")
                        self.guard(db, episode, intent)
                        if not self.timely(intent):
                            raise Refused("Le créneau ne permet plus une écriture.")
                    actionable = True
                except Refused as exc:
                    reason = str(exc)
            return {
                "episode": episode,
                "intent": intent,
                "digest": digest(intent),
                "phase": phase,
                "reason": reason,
                "can_close_uncertain": uncertain,
                "can_approve": actionable and receipt is None,
                "can_resume_readback": actionable and receipt is not None,
                "decision": report,
                "decision_sha256": digest(report) if report else None,
                "receipt": receipt,
                "attempts": [
                    dict(r)
                    for r in db.execute(
                        "SELECT seq,at,status,stage,detail FROM cu_results "
                        "WHERE episode=? ORDER BY seq",
                        (episode,),
                    )
                ],
                "effect_on_pressure": "not_measured",
                "events": [
                    dict(event)
                    for event in db.execute(
                        "SELECT seq,at,event,detail FROM audit WHERE episode=? ORDER BY seq",
                        (episode,),
                    )
                ],
            }

    def settle_expired(self, db: sqlite3.Connection, row: sqlite3.Row) -> bool:
        if row["phase"] not in ("running", "reading") or self.clock() < moment(row["lease_until"]):
            return False
        ep = str(row["episode"])
        status = (
            "unverified_write"
            if self.order(db, ep)
            else "indeterminate"
            if row["phase"] == "reading" or self.ambiguous(db, ep)
            else "not_written"
        )
        note = "Bail expiré : rapprocher la tâche et son reçu avant toute reprise."
        db.execute(
            "UPDATE tasks SET phase='review',token=NULL,lease_until=NULL,reason=? WHERE episode=?",
            (note, ep),
        )
        self.event(db, ep, "lease_expired", note)
        self.result(db, ep, status, "lease_expired", note)
        return True

    def approve(self, episode: str, approved_digest: str) -> dict[str, Any]:
        # Older cockpits used /approve for receipt recovery. Keep that request read-only
        # with respect to the desk, and never label it as a new human approval.
        return self._queue_request(episode, approved_digest, readback_only=False)

    def close_uncertain(self, episode: str, approved_digest: str) -> dict[str, Any]:
        with self.tx() as db:
            row = self.task(db, episode)
            if not secrets.compare_digest(digest(json.loads(row["intent"])), approved_digest):
                raise Refused("Empreinte différente de la proposition.")
            expired = self.settle_expired(db, row)
            if row["phase"] != "closed_uncertain":
                if (
                    (not expired and row["phase"] != "review")
                    or self.order(db, episode) is not None
                    or not self.ambiguous(db, episode)
                ):
                    raise Refused("Seul un envoi incertain sans reçu peut être clôturé.")
                note = "Clôture opérateur. Résultat inconnu, ne pas répéter la demande."
                db.execute(
                    "UPDATE tasks SET phase='closed_uncertain',reason=? WHERE episode=?",
                    (note, episode),
                )
                self.event(db, episode, "operator_closed_uncertain", approved_digest)
        return self.view(episode)

    def resume_readback(self, episode: str, approved_digest: str) -> dict[str, Any]:
        return self._queue_request(episode, approved_digest, readback_only=True)

    def _queue_request(
        self, episode: str, approved_digest: str, *, readback_only: bool
    ) -> dict[str, Any]:
        refusal: Refused | None = None
        with self.tx() as db:
            row = self.task(db, episode)
            intent = json.loads(row["intent"])
            if not intent or not secrets.compare_digest(digest(intent), approved_digest):
                raise Refused("La proposition approuvée ne correspond pas à cette archive.")
            expired = self.settle_expired(db, row)
            phase = "review" if expired else row["phase"]
            receipt = self.order(db, episode)
            if receipt is not None:
                self.check_readback(db, episode, intent, receipt)
                if phase == "review":
                    db.execute(
                        "UPDATE tasks SET phase='readback_queued',reason=NULL WHERE episode=?",
                        (episode,),
                    )
                    self.event(db, episode, "readback_queued", approved_digest)
            elif phase == "closed_uncertain":
                raise Refused("Envoi clôturé sans confirmation.")
            elif readback_only or phase in ("reading", "readback_queued"):
                refusal = Refused("Aucun reçu : une relecture ne peut pas autoriser une écriture.")
            elif phase not in ("approved", "running", *TERMINAL):
                if phase not in ("proposed", "review"):
                    raise Refused("Cette proposition ne peut pas être approuvée.")
                try:
                    if self.ambiguous(db, episode):
                        raise Refused(
                            "Envoi incertain : vérification humaine avant toute nouvelle tâche."
                        )
                    if not self.timely(intent):
                        raise Refused("Le créneau ne permet plus une écriture.")
                    self.guard(db, episode, intent)
                except Refused as exc:
                    # An operator arriving before the queue sweep must not erase the lost attempt.
                    refusal = exc
                else:
                    db.execute(
                        "UPDATE tasks SET phase='approved',token=NULL,lease_until=NULL,reason=NULL "
                        "WHERE episode=?",
                        (episode,),
                    )
                    self.event(db, episode, "human_approved", approved_digest)
        if refusal:
            raise refusal
        return self.view(episode)

    def approved(self) -> list[str]:
        with self.tx() as db:
            rows = db.execute("SELECT * FROM tasks WHERE phase IN ('running','reading')").fetchall()
            for row in rows:
                self.settle_expired(db, row)
            return [
                str(row[0])
                for row in db.execute(
                    "SELECT episode FROM tasks WHERE phase IN ('approved','readback_queued') "
                    "ORDER BY episode"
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
            if row["phase"] not in ("approved", "readback_queued"):
                raise Refused("Une approbation humaine explicite est requise.")
            intent = json.loads(row["intent"])
            already_written = self.order(db, episode) is not None
            if not already_written and (
                row["phase"] == "readback_queued" or self.ambiguous(db, episode)
            ):
                detail = "Envoi incertain ou reçu absent : reprise en écriture interdite."
                db.execute(
                    "UPDATE tasks SET phase='review',reason=? WHERE episode=?", (detail, episode)
                )
                self.event(db, episode, "human_review", detail)
                stage = "before_readback" if row["phase"] == "readback_queued" else "before_claim"
                self.result(db, episode, "indeterminate", stage, detail)
                return None
            if not already_written:
                try:
                    if not self.timely(intent):
                        raise Refused("Le créneau ne permet plus une écriture.")
                    self.guard(db, episode, intent, queue=True)
                    self.check_approval(db, episode, intent)
                except Refused as exc:
                    db.execute(
                        "UPDATE tasks SET phase='review',reason=? WHERE episode=?",
                        (str(exc), episode),
                    )
                    self.event(db, episode, "human_review", str(exc))
                    self.result(db, episode, "not_written", "before_claim", str(exc))
                    return None
            token = secrets.token_hex(32)
            db.execute(
                "UPDATE tasks SET phase=?,token=?,lease_until=?,reason=NULL WHERE episode=?",
                (
                    "reading" if already_written else "running",
                    token,
                    (now + LEASE).isoformat(),
                    episode,
                ),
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
        if not self.owns_live_lease(row, token):
            raise Refused("Autorisation absente ou expirée.")
        return cast(dict[str, str], json.loads(row["intent"]))

    def desk_write(self, episode: str, token: str, unit: str) -> dict[str, str]:
        return self.apply(episode, token, f"priority-{unit}")

    def assignment(self, episode: str, token: str) -> tuple[dict[str, str], bool]:
        """Only the leased command and whether to read back; never load the whole journal."""
        with self.reader() as db:
            intent = self.owner(db, episode, token)
            written = self.order(db, episode) is not None
            if not written:
                self.check_write_attempt(db, episode, token)
            return intent, written

    @staticmethod
    def check_approval(db: sqlite3.Connection, episode: str, intent: dict[str, str]) -> None:
        approved = db.execute(
            "SELECT detail FROM audit WHERE episode=? AND event='human_approved' "
            "ORDER BY seq DESC LIMIT 1",
            (episode,),
        ).fetchone()
        if not approved or approved["detail"] != digest(intent):
            raise Refused("Cette commande exacte n’a pas été approuvée.")

    def check_readback(
        self, db: sqlite3.Connection, episode: str, intent: dict[str, str], receipt: dict[str, str]
    ) -> None:
        if receipt.get("digest") != digest(intent) or receipt.get("episode") != episode:
            raise Refused("Reçu non concordant : aucune reprise.")
        self.check_approval(db, episode, intent)

    def apply(self, episode: str, token: str, target: str) -> dict[str, str]:
        # Released after the desk commit: the H4 revision cannot move between check and write.
        with ExitStack() as fence, self.tx() as db:
            intent = self.owner(db, episode, token)
            if target != expected_target(intent):
                raise Refused("Le contrôle ne correspond pas à l’action approuvée.")
            existing = self.order(db, episode)
            if existing is not None:
                self.check_readback(db, episode, intent, existing)
                return existing
            self.check_write_attempt(db, episode, token)
            db.execute("SAVEPOINT desk_attempt")
            try:
                return self.write_checked(db, episode, intent, fence, token)
            except Refused as exc:
                # The desk itself confirms rejection, in the same transaction as its object.
                db.execute("ROLLBACK TO desk_attempt")
                refusal = exc
                # Only this desk rollback proves no write, and only for this dispatch.
                dispatch = db.execute(
                    "SELECT p.dispatch_seq FROM cu_dispatch_proofs p "
                    "JOIN audit a ON a.seq=p.dispatch_seq WHERE a.episode=? "
                    "AND a.event='submit_dispatched' AND p.lease_hash=? AND p.no_write_seq IS NULL",
                    (episode, digest(token)),
                ).fetchone()
                if dispatch is not None:
                    proof = self.event(db, episode, "desk_confirmed_no_write", str(dispatch[0]))
                    db.execute(
                        "UPDATE cu_dispatch_proofs SET no_write_seq=? WHERE dispatch_seq=?",
                        (proof, dispatch[0]),
                    )
                if isinstance(exc, LeaseLost):
                    self.settle_expired(db, self.task(db, episode))
                elif isinstance(exc, ReferenceBusy):
                    db.execute(
                        "UPDATE tasks SET phase='review',token=NULL,lease_until=NULL,reason=? "
                        "WHERE episode=?",
                        (str(exc), episode),
                    )
                    self.event(db, episode, "human_review", str(exc))
                    self.result(db, episode, "not_written", "desk", str(exc))
                else:
                    detail = str(exc)
                    db.execute(
                        "UPDATE tasks SET phase='rejected',token=NULL,lease_until=NULL,reason=? "
                        "WHERE episode=?",
                        (detail, episode),
                    )
                    self.event(db, episode, "desk_rejected", detail)
                    self.result(db, episode, "rejected", "desk", detail)
            finally:
                db.execute("RELEASE desk_attempt")
        raise refusal

    def renew(self, episode: str, token: str, deadline: datetime) -> bool:
        """Extend the live lease. Return whether another renewal should be scheduled."""
        with self.tx() as db:
            row = self.task(db, episode)
            if not self.owns_live_lease(row, token):
                return False
            now = self.clock()
            previous = moment(row["lease_until"])
            if now >= previous:
                return False
            until = min(now + LEASE, deadline)
            if until <= previous:
                return previous < deadline
            db.execute(
                "UPDATE tasks SET lease_until=? WHERE episode=?", (until.isoformat(), episode)
            )
            return until < deadline

    def owns_live_lease(self, row: sqlite3.Row, token: str) -> bool:
        return bool(
            row["phase"] in ("running", "reading")
            and row["token"]
            and secrets.compare_digest(str(row["token"]), token)
            and self.clock() < moment(str(row["lease_until"]))
        )

    def write_checked(
        self,
        db: sqlite3.Connection,
        episode: str,
        intent: dict[str, str],
        fence: ExitStack,
        token: str,
    ) -> dict[str, str]:
        if not self.timely(intent):
            raise Refused("Créneau expiré avant le clic.")
        self.check_approval(db, episode, intent)
        report = self.guard(db, episode, intent, fence=fence)
        # The H4 lock may have been awaited: judge time and lease again, before any mutation.
        if not self.timely(intent):
            raise Refused("Créneau expiré pendant l’attente du bulletin de référence.")
        if not self.owns_live_lease(self.task(db, episode), token):
            raise LeaseLost("Bail expiré pendant l’attente du bulletin de référence.")
        if intent["action"] != CLEANING:
            action = intent["action"]
            before = report["source"]["state"]["objects"][action]
            # The actuator uses its own versioned desk contract, not the simulated output.
            case = CASES[action]
            if (
                before != case.before
                or digest(before) != intent["input"]
                or digest(case.after) != intent["output"]
            ):
                raise Refused("Le contrat a changé depuis l’approbation.")
            changed = db.execute(
                "UPDATE cu_objects SET payload=? WHERE episode=? AND payload=?",
                (canonical(case.after), episode, canonical(before)),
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
        with self.reader() as db:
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
            self.result(
                db, episode, "verified", "readback", "Écriture vérifiée par relecture du poste."
            )

    def hold(self, episode: str, token: str, reason: str, stage: str = "before_submit") -> None:
        safe = reason[:160]
        with self.tx() as db:
            row = self.task(db, episode)
            if row["token"] != token or self.settle_expired(db, row):
                return
            if db.execute(
                "UPDATE tasks SET phase='review',token=NULL,lease_until=NULL,reason=? "
                "WHERE episode=? AND token=?",
                (safe, episode, token),
            ).rowcount:
                self.event(db, episode, "human_review", safe)
                status = (
                    "unverified_write"
                    if self.order(db, episode)
                    else "indeterminate"
                    if row["phase"] == "reading"
                    or self.ambiguous(db, episode)
                    or stage in ("submit", "readback")
                    else "not_written"
                )
                self.result(db, episode, status, stage, safe)
