"""Fail-closed ledger for one synthetic computer-use action per archived episode."""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from services.cu_sandbox import decisions, pressure, replay
from services.cu_sandbox.decisions import canonical as canonical
from services.cu_sandbox.decisions import digest as digest
from services.cu_sandbox.workflows import CASES, CLEANING, expected_target

MODEL = "Qwen/Qwen3.5-27B"
ACTION = "request_cleaning_priority"
LEASE = timedelta(seconds=90)
TERMINAL = ("verified", "observed")


class Refused(ValueError):
    """Safe public failure without model or patient payloads."""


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


def h4_comparison(
    archive: dict[str, Any], site: str
) -> tuple[dict[str, Any], dict[str, str] | None]:
    """Keep archived paired estimates and unit guardrails, not a reconstruction by the LLM."""
    plan = archive.get("shift_plan") or {}
    nominal = plan.get("nominal") or {}
    arms = archive.get("plans") or []
    ref = [a for a in arms if a.get("id") == "no_op"]
    alt = [a for a in arms if a.get("id") == "shift-change"]
    check = (alt[0].get("verification") or {}) if len(alt) == 1 else {}
    raw = [nominal.get("gain_patient_minutes"), nominal.get("gain_lower_95")]
    nums = [float(x) for x in raw if isinstance(x, (float, int)) and not isinstance(x, bool)]
    finite = len(nums) == 2 and all(math.isfinite(x) for x in nums)
    samples = check.get("samples")
    units = nominal.get("unit_wait_effects") or {}
    issued = archive.get("issued_at")
    as_of = archive.get("knowledge_at")
    ok = False
    try:
        intent = command(archive, site)
        if intent and finite and isinstance(as_of, str) and isinstance(issued, str):
            ok = bool(
                archive["horizon_hours"] == 4
                and len(ref) == 1
                and ref[0].get("executable_at_issue") is True
                and len(alt) == 1
                and alt[0].get("requires_unit_review") is False
                and alt[0].get("benefit_unconfirmed") is False
                and set(units) == {intent["unit"], intent["from_unit"]}
                and all(v.get("requires_review") is False for v in units.values())
                and type(samples) is int
                and samples >= 8
                and samples == plan.get("samples")
                and nums == [check.get("gain_vs_no_op"), check.get("gain_lower_95")]
                and 0 < nums[1] <= nums[0]
                and moment(archive["observations_available_at"]) <= moment(as_of) <= moment(issued)
                and moment(plan["recorded_at"]) <= moment(as_of)
                and moment(as_of) + timedelta(minutes=alt[0]["cleaning_priority"]["start_min"])
                == moment(intent["start"])
                and moment(as_of) + timedelta(minutes=alt[0]["cleaning_priority"]["end_min"])
                == moment(intent["end"])
            )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        intent = None
    if not ok:
        intent = None
    evidence = {
        "engine": "archived-latent-h4/v1",
        "episode": archive.get("forecast_id"),
        "site": site,
        "situation": "shift-plan-h4",
        "as_of": as_of,
        "reference": "no_op",
        "source": {
            "archive_sha256": digest(archive),
            "input_sha256": archive.get("input_sha256"),
            "bundle": archive.get("bundle_id"),
            "issued_at": issued,
            "verification_samples": samples,
            "unit_wait_effects": units,
        },
        "facts": [
            f"Plan consigné : {plan.get('planned_unit_id') or 'non renseigné'}.",
            f"Unité alternative : {plan.get('alternative_unit_id') or 'non renseignée'}.",
        ],
        "metrics": ["Gain d’attente (min-patients)", "Borne inférieure à 95 % (min-patients)"],
        "arms": [
            {
                "id": a["id"],
                "label": "Conserver le plan"
                if a["id"] == "no_op"
                else "Changer la priorité de bionettoyage",
                "eligible": a.get("available_to_recommend") is True,
                "values": [0, 0] if a["id"] == "no_op" else nums if finite else None,
                "note": "Référence appariée."
                if a["id"] == "no_op"
                else f"Vérification indépendante : {samples or 0} tirages.",
            }
            for a in [*ref, *alt]
        ],
        "selected": "shift-change" if intent else None,
        "target": expected_target(intent) if intent else None,
        "reason": "Gain vérifié dans la simulation ; les limites par unité sont respectées."
        if intent
        else "Le plan conservé, les garde-fous ou les preuves H4 ne permettent pas d’agir.",
        "limits": "Gain H4 simulé et archivé, non observé à l’hôpital.",
    }
    return evidence, intent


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
            "desk_rejected": "rejected",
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
                    cutoff = pressure.stamp(archive.get("knowledge_at"))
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
        report, intent = h4_comparison(archive, site)
        with self.tx() as db:
            ex = db.execute("SELECT episode FROM exercises WHERE key=?", (str(key),)).fetchone()
            if ex is None or ex["episode"] not in (None, episode):
                raise Refused("Épisode différent de l’exercice créé sur ce poste.")
            if ex["episode"] is None:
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
        elif report["engine"] != "archived-latent-h4/v1" or intent["arm"] != "shift-change":
            raise Refused("Le bras H4 approuvé ne correspond pas.")
        return report

    def replay_comparison(
        self, episode: str, lookup: Callable[[str], dict[str, Any] | None]
    ) -> dict[str, str]:
        """No lease, no approval, no write. H4 checks its archive, not a new Monte Carlo run."""
        with self.reader() as db:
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
            elif saved["engine"] == "archived-latent-h4/v1":
                archive = lookup(episode)
                if not archive or archive.get("hospital_id") != saved["site"]:
                    raise Refused("Archive H4 d’origine indisponible.")
                result, _ = h4_comparison(archive, saved["site"])
                mode = "h4_archive_matched"
            else:
                raise Refused("Version de comparaison inconnue.")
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
        return moment(intent["issued_at"]) <= self.clock() < moment(intent["start"])

    def result(
        self, db: sqlite3.Connection, episode: str, status: str, stage: str, detail: str
    ) -> None:
        db.execute(
            "INSERT INTO cu_results(episode,at,status,stage,detail) VALUES(?,?,?,?,?)",
            (episode, self.clock().isoformat(), status, stage, detail),
        )

    @staticmethod
    def ambiguous(db: sqlite3.Connection, episode: str) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM audit WHERE episode=? AND event='submit_dispatched' "
                "UNION ALL SELECT 1 FROM cu_results WHERE episode=? "
                "AND status='indeterminate' LIMIT 1",
                (episode, episode),
            ).fetchone()
        )

    def submitting(self, episode: str, token: str) -> None:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            self.guard(db, episode, intent)
            self.check_approval(db, episode, intent)
            if self.ambiguous(db, episode) or not self.timely(intent):
                raise Refused("Nouvel envoi refusé : vérifier le poste.")
            self.event(db, episode, "submit_dispatched", digest(intent))

    def view(self, episode: str) -> dict[str, Any]:
        with self.reader() as db:
            row = self.task(db, episode)
            intent = json.loads(row["intent"])
            receipt = self.order(db, episode)
            active = bool(row["token"] and self.clock() < moment(str(row["lease_until"])))
            expired = row["phase"] == "running" and not active
            phase = "review" if expired else row["phase"]
            reason = "Bail expiré : vérifier avant de reprendre." if expired else row["reason"]
            report = self.evidence(db, episode)
            actionable = False
            if intent and not active and phase in ("proposed", "review"):
                try:
                    if not receipt:
                        if self.ambiguous(db, episode):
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
                "can_approve": actionable,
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
                if self.order(db, episode) is None:
                    if self.ambiguous(db, episode):
                        raise Refused(
                            "Envoi incertain : vérification humaine avant toute nouvelle tâche."
                        )
                    self.guard(db, episode, intent)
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
            # Lost workers cannot report their own failure. Never resubmit an expired lease.
            rows = db.execute(
                "SELECT episode FROM tasks WHERE phase='running' AND lease_until<=?",
                (self.clock().isoformat(),),
            ).fetchall()
            for row in rows:
                ep = str(row["episode"])
                status = (
                    "unverified_write"
                    if self.order(db, ep)
                    else "indeterminate"
                    if self.ambiguous(db, ep)
                    else "not_written"
                )
                note = "Bail expiré : rapprocher la tâche et son reçu avant toute reprise."
                db.execute(
                    "UPDATE tasks SET phase='review',token=NULL,lease_until=NULL,reason=? "
                    "WHERE episode=?",
                    (note, ep),
                )
                self.event(db, ep, "lease_expired", note)
                self.result(db, ep, status, "lease_expired", note)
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
            if not already_written:
                try:
                    if not self.timely(intent):
                        raise Refused("Le créneau ne permet plus une écriture.")
                    self.guard(db, episode, intent)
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

    @staticmethod
    def check_approval(db: sqlite3.Connection, episode: str, intent: dict[str, str]) -> None:
        approved = db.execute(
            "SELECT detail FROM audit WHERE episode=? AND event='human_approved' "
            "ORDER BY seq DESC LIMIT 1",
            (episode,),
        ).fetchone()
        if not approved or approved["detail"] != digest(intent):
            raise Refused("Cette commande exacte n’a pas été approuvée.")

    def apply(self, episode: str, token: str, target: str) -> dict[str, str]:
        with self.tx() as db:
            intent = self.owner(db, episode, token)
            if target != expected_target(intent):
                raise Refused("Le contrôle ne correspond pas à l’action approuvée.")
            existing = self.order(db, episode)
            if existing is not None:
                return existing
            db.execute("SAVEPOINT desk_attempt")
            try:
                return self.write_checked(db, episode, intent)
            except Refused as exc:
                # The desk itself confirms rejection, in the same transaction as its object.
                db.execute("ROLLBACK TO desk_attempt")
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
        raise Refused(detail)

    def write_checked(
        self, db: sqlite3.Connection, episode: str, intent: dict[str, str]
    ) -> dict[str, str]:
        if not self.timely(intent):
            raise Refused("Créneau expiré avant le clic.")
        self.check_approval(db, episode, intent)
        report = self.guard(db, episode, intent)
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
            self.result(
                db, episode, "verified", "readback", "Écriture vérifiée par relecture du poste."
            )

    def hold(self, episode: str, token: str, reason: str, stage: str = "before_submit") -> None:
        safe = reason[:160]
        with self.tx() as db:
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
                    if stage in ("submit", "readback")
                    else "not_written"
                )
                self.result(db, episode, status, stage, safe)
