"""Compare immutable issues with their own model pair, outside the archive transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from typing import Any

from services.cu_sandbox import reference

from .guard_comparison import compare
from .learning import WorldArchive, archived_result, decode_blob, load_net
from .model import ModelUnavailable
from .scenario_contract import ScenarioRequest


def artifact(db: sqlite3.Connection, digest: str) -> bytes:
    row = db.execute("SELECT content FROM scenario_artifacts WHERE sha=?", (digest,)).fetchone()
    if not row or hashlib.sha256(row[0]).hexdigest() != digest:
        raise ModelUnavailable("Missing or inconsistent comparison artifact")
    return bytes(row[0])


def comparison(
    world: WorldArchive,
    fid: str,
    *,
    follow: bool = False,
    known: str | None = None,
    hospital: str | None = None,
) -> dict[str, Any] | None:
    if not world.path.is_file():
        return None
    with closing(world.db()) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT json_extract(result,'$.reference_key'),"
            "json_extract(result,'$.hospital_id'),json_extract(result,'$.mode') "
            "FROM scenario_issues WHERE id=?",
            (fid,),
        ).fetchone()
        if not row or (hospital is not None and row[1] != hospital):
            return None
        key, site, mode = row
        if follow:
            if mode != "live" or not key:
                raise ValueError("Suivi indisponible pour cette archive.")
            latest = db.execute(
                "SELECT forecast_id,conflict FROM scenario_reference_heads WHERE key=?", (key,)
            ).fetchone()
            if not latest or latest[1]:
                raise ValueError("Bulletins absents ou contradictoires. Vérifiez la source.")
            fid = latest[0]
        record = db.execute(
            "SELECT rowid,effective_request,result,graph_sha,heads_sha "
            "FROM scenario_issues WHERE id=?",
            (fid,),
        ).fetchone()
        if not record:
            return None
        index, raw, payload, graph, heads = record
        result = archived_result(payload, fid)
        if (
            result["hospital_id"] != site
            or result["mode"] != mode
            or result.get("reference_key") != key
            or (key and reference.key_of(reference.scope_of(result)) != key)
        ):
            raise ModelUnavailable("Inconsistent comparison scope")
        if follow and fid == known:
            return {"unchanged": True, "forecast_id": fid}
        req = ScenarioRequest.model_validate_json(raw)
        if (
            req.origin.hospital_id != site
            or req.origin.at.isoformat() != result["decision_at"]
            or req.origin.observed_at.isoformat() != result["observed_at"]
            or [w.id for w in req.origin.wards] != result["unit_ids"]
            or req.horizon_hours != result["horizon_hours"]
            or graph != result["graph_sha256"]
            or heads != result["heads_sha256"]
        ):
            raise ModelUnavailable("Inconsistent archived request")
        graph_bytes, head_bytes = artifact(db, graph), artifact(db, heads)
        history = []
        if mode == "live" and key:
            # Old stores have no time index. Bound both the scan and retained payload.
            for pid, body in db.execute(
                "SELECT id,result FROM scenario_issues WHERE rowid<? ORDER BY rowid DESC LIMIT 32",
                (index,),
            ):
                prior = archived_result(body, pid)
                if (
                    prior.get("reference_key") != key
                    or prior.get("mode") != "live"
                    or prior.get("reference_revision") is None
                    or prior["issued_at"] > result["decision_at"]
                    or reference.key_of(reference.scope_of(prior)) != key
                ):
                    continue
                plan = next(p for p in prior["plans"] if p["id"] == "no_op")
                history.append(
                    {
                        **{
                            k: prior[k]
                            for k in (
                                "forecast_id",
                                "decision_at",
                                "reference_revision",
                                "observed_at",
                                "issued_at",
                                "target_times",
                                "unit_ids",
                                "hospital_id",
                                "horizon_hours",
                            )
                        },
                        "plans": [{k: plan[k] for k in ("id", "lower90", "upper90")}],
                    }
                )
    # Two different revisions at one cutoff leave the historical reference ambiguous.
    revisions: dict[str, set[int]] = {}
    for point in history:
        revisions.setdefault(point["decision_at"], set()).add(point["reference_revision"])
    history = [point for point in history if len(revisions[point["decision_at"]]) == 1]
    data = compare(req, result, load_net(decode_blob(graph_bytes)), json.loads(head_bytes), history)
    points = {
        p["observed_at"]: p["forecast_id"]
        for p in reversed(history)
        if p["observed_at"] < result["observed_at"]
    }
    data.update(
        followable=bool(key and mode == "live"),
        previous=[{"at": t, "id": points[t]} for t in sorted(points)[-4:]],
    )
    return data


def recent(world: WorldArchive, hospital: str) -> list[dict[str, Any]]:
    """Only uncontested live heads of the configured site. Do not list replay packets."""
    if not world.path.is_file():
        return []
    with closing(world.db()) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='scenario_reference_heads'"
        ).fetchone():
            return []
        rows = db.execute(
            "SELECT h.key,i.id,i.result FROM scenario_reference_heads h "
            "JOIN scenario_issues i ON i.id=h.forecast_id WHERE h.conflict=0 "
            "ORDER BY h.knowledge_at DESC,h.key LIMIT 5"
        )
        points = []
        for key, fid, body in rows:
            item = archived_result(body, fid)
            if (
                item.get("mode") == "live"
                and item.get("hospital_id") == hospital
                and item.get("reference_key") == key
                and reference.key_of(reference.scope_of(item)) == key
            ):
                points.append(
                    {
                        k: item[k]
                        for k in ("forecast_id", "observed_at", "horizon_hours", "unit_ids")
                    }
                )
        return points
