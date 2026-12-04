"""Local, immutable issues of the operational scenario engine."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Literal

import numpy as np

from hospitalos.operational.contract import instant
from services.cu_sandbox import reference

from . import scenarios
from .calibration import residual_history
from .learning import (
    OnlineWorld,
    WorldArchive,
    archived_result,
    decode_blob,
    encode_blob,
    load_net,
    model_payload,
    scenario_channel,
)
from .model import ModelUnavailable
from .scenario_contract import OperationalControls, ScenarioRequest
from .scenarios import check_coefficients, explore, heads, select_plans, validate_scenario_heads
from .shift_plan import shift_status


class RetryConflict(ValueError):
    """A source reused an idempotency key for a different input."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def bundle_id(graph_sha256: str, heads_sha256: str, calibration_sha256: str) -> str:
    """Identity of the components used together at issue, independent of the site counter."""
    return _sha(_json([graph_sha256, heads_sha256, calibration_sha256]).encode())


def _store_artifact(db: sqlite3.Connection, sha: str, blob: bytes) -> None:
    inserted = db.execute("INSERT OR IGNORE INTO scenario_artifacts VALUES(?,?)", (sha, blob))
    if not inserted.rowcount:
        existing = db.execute(
            "SELECT content FROM scenario_artifacts WHERE sha=?", (sha,)
        ).fetchone()
        if existing is None or existing[0] != blob:
            raise ModelUnavailable("Archived artifact does not match its digest")


def register_heads(
    world: OnlineWorld,
    hospital_id: str,
    channel: str,
    graph_sha256: str,
    coefficients: dict[str, Any],
    trained_until: datetime,
    available_at: datetime,
) -> str:
    """Publish fitted coefficients for one local graph and scenario channel."""
    check_coefficients(coefficients)
    trained, available = instant(trained_until), instant(available_at)
    if not channel or not (
        instant(datetime.fromisoformat(coefficients["available_from"])) <= available
        and trained <= available
    ):
        raise ValueError("Coefficients cannot precede their required inputs")
    content = _json(coefficients).encode()
    fingerprint = _sha(content)
    key = (hospital_id, channel, graph_sha256, available.isoformat())
    with closing(world.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT trained_until,heads_sha FROM scenario_head_versions "
            "WHERE hospital_id=? AND channel=? AND graph_sha=? AND available_at=?",
            key,
        ).fetchone()
        if previous is not None:
            if previous != (trained.isoformat(), fingerprint):
                raise ValueError("Conflicting coefficients at the same publication time")
            _store_artifact(db, fingerprint, content)
            return fingerprint
        _, graph_at, state = world.weights(db, hospital_id)
        current_sha = _sha(encode_blob(model_payload(state)["weights"]))
        if graph_sha256 != current_sha or trained < datetime.fromisoformat(graph_at):
            raise ValueError("Fitted heads require the declared graph at training time")
        _store_artifact(db, fingerprint, content)
        db.execute(
            "INSERT OR IGNORE INTO scenario_head_versions VALUES(?,?,?,?,?,?)",
            (*key, trained.isoformat(), fingerprint),
        )
    return fingerprint


def receive_request(body: dict[str, Any], received: datetime) -> tuple[ScenarioRequest, datetime]:
    """Live data become usable at receipt; retain the caller's bulletin time axis."""
    origin = body.get("origin")
    if not isinstance(origin, dict) or not isinstance(origin.get("at"), (str, datetime)):
        raise ValueError("A dated origin is required")
    value = origin["at"]
    anchor = instant(value if isinstance(value, datetime) else datetime.fromisoformat(value))
    if anchor > received:
        raise ValueError("A live packet cannot originate in the future")
    # The physical timestamp stays in each frame; only the information cutoff advances.
    req = ScenarioRequest.model_validate({**body, "origin": {**origin, "at": received}})
    if req.origin.history[-1].at > anchor:
        raise ValueError("Latest physical frame follows the packet's declared reference")
    if anchor == received:
        return req, anchor

    # Each issued index describes a half-hour interval starting at the packet reference.
    # Preserve its duration; outside the bulletin use the ordinary (zero-index) context.
    offset = (received - anchor).total_seconds() / 1800
    whole = int(offset)
    fraction = offset - whole

    def shift(values: tuple[float, ...]) -> tuple[float, ...]:
        return tuple(
            (values[i] if i < len(values) else 0.0) * (1 - fraction)
            + (values[i + 1] if i + 1 < len(values) else 0.0) * fraction
            for i in range(whole, whole + len(values))
        )

    context = {
        uid: bulletin.model_copy(
            update={
                key: shift(getattr(bulletin, key))
                for key in ("programmed_activity", "weather_anomaly", "gathering_activity")
            }
        )
        for uid, bulletin in req.context.items()
    }
    return req.model_copy(update={"context": context}), anchor


def get_issue(world: WorldArchive, fid: str) -> dict[str, Any] | None:
    with closing(world.db()) as db:
        row = db.execute("SELECT result FROM scenario_issues WHERE id = ?", (fid,)).fetchone()
    return archived_result(row[0], fid) if row else None


def _source_json(source: dict[str, Any]) -> str:
    packet = dict(source)
    if isinstance(source.get("origin"), dict):
        origin = dict(source["origin"])
        # The model canonicalizes these sets by identity. Preserve the order of
        # the time series and of other caller-provided sequences.
        for field in ("wards", "edges", "commitments"):
            if isinstance(origin.get(field), list):
                origin[field] = sorted(origin[field], key=_json)
        packet["origin"] = origin
    if isinstance(source.get("bed_turnover"), dict):
        snapshot = dict(source["bed_turnover"])
        if isinstance(snapshot.get("jobs"), list):
            snapshot["jobs"] = sorted(snapshot["jobs"], key=_json)
        packet["bed_turnover"] = snapshot
    return _json(packet)


def _cached(db: sqlite3.Connection, fid: str, packet_hash: str) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT input_hash,result FROM scenario_issues WHERE id=? UNION ALL "
        "SELECT input_hash,NULL FROM scenario_pending_keys WHERE id=?",
        (fid, fid),
    ).fetchone()
    if row is None:
        return None
    if row[0] != packet_hash:
        raise RetryConflict("Idempotency key already belongs to a different packet")
    return archived_result(row[1], fid) if row[1] is not None else None


def previous_delivery(world: WorldArchive, body: dict[str, Any], key: str) -> dict[str, Any] | None:
    if not 1 <= len(key) <= 160:
        raise ValueError("Idempotency-Key must contain 1 to 160 characters")
    origin = body.get("origin")
    if not isinstance(origin, dict) or not isinstance(origin.get("hospital_id"), str):
        return None
    if not world.path.exists():
        return None
    fid = _sha(_json(["live", origin["hospital_id"], ["retry", key]]).encode())
    with closing(world.db()) as db:
        # A concurrent first request may still be creating the schema. issue()
        # checks the key again after initialization and inside the commit transaction.
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scenario_pending_keys'"
        ).fetchone():
            return None
        return _cached(db, fid, _sha(_source_json(body).encode()))


def _record_shift(
    db: sqlite3.Connection, req: ScenarioRequest, received: datetime
) -> dict[str, str]:
    """Freeze the live comparator before inference, including concurrent deliveries."""
    plan = req.shift_plan
    assert plan is not None
    window = {
        "hospital_id": req.origin.hospital_id,
        "units": sorted(req.thresholds),
        "start_at": plan.start_at.isoformat(),
        "end_at": plan.end_at.isoformat(),
    }
    key = _sha(_json(window).encode())
    inherited = req.bed_turnover.confirmed_priority if req.bed_turnover else None
    inherited_priority = None
    if (
        plan.planned_unit_id is None
        and inherited is not None
        and inherited.start_at < plan.end_at
        and plan.start_at < inherited.end_at
    ):
        inherited_priority = inherited.model_dump(mode="json")
    initial = _json(
        {
            **window,
            "unit": plan.planned_unit_id,
            "recorded_at": plan.recorded_at.isoformat(),
            "inherited_priority": inherited_priority,
        }
    )
    db.execute(
        "INSERT OR IGNORE INTO shift_plan_records VALUES(?,?,?)",
        (key, initial, received.isoformat()),
    )
    saved, stamp = db.execute(
        "SELECT initial_plan,received_at FROM shift_plan_records WHERE id=?", (key,)
    ).fetchone()
    if saved != initial:
        raise RetryConflict("Another initial plan is already recorded for these wards and window")
    return {"id": key, "received_at": stamp}


def issue(
    world: OnlineWorld,
    req: ScenarioRequest,
    source: dict[str, Any],
    anchor: datetime,
    mode: Literal["live", "replay"],
    received: datetime,
    retry_key: str | None,
    clock: Callable[[], datetime],
) -> dict[str, Any]:
    if mode == "live" and req.shared_resources:
        raise ValueError("Shared dispatch is available in scenario replay only")
    if mode == "live" and req.delay_learning is not None:
        raise ValueError("Learned delays are experimental and available in scenario replay only")
    cutoff = req.origin.at
    if cutoff > received:
        raise ValueError("Decision time cannot follow the server clock")
    packet_hash = _sha(_source_json(source).encode())
    logical_key = ["retry", retry_key] if retry_key else ["issue", cutoff.isoformat(), packet_hash]
    # A new replay must not silently return a pre-upgrade table for the same fixture.
    # Preserve existing GET links and live retry identities across engine upgrades.
    if mode == "replay":
        logical_key.append(scenarios.engine_revision(req))
    fid = _sha(_json([mode, req.origin.hospital_id, logical_key]).encode())

    # Read the checkpoint consistently, then release the database during inference.
    with closing(world.db()) as db:
        db.execute("BEGIN")
        cached = _cached(db, fid, packet_hash)
        if cached is not None:
            return cached
        residuals = (
            residual_history(db, req.origin, scenario_channel(req)) if mode == "live" else []
        )
        if mode == "live":
            version, trained_at, state = world.weights(db, req.origin.hospital_id)
        else:
            version, trained_at, state = db.execute(
                "SELECT version,cutoff,data FROM model WHERE id=1"
            ).fetchone()
        if cutoff < datetime.fromisoformat(trained_at):
            prior = None
            if mode == "live":
                prior = db.execute(
                    "SELECT version,cutoff,weights FROM previous_graphs "
                    "WHERE hospital_id=? AND cutoff<=? ORDER BY version DESC LIMIT 1",
                    (req.origin.hospital_id, cutoff.isoformat()),
                ).fetchone()
            if prior is None:
                raise ValueError("Forecast predates the applicable model weights")
            version, trained_at, model_bytes = prior
            weight_map = decode_blob(model_bytes)
        else:
            weight_map = model_payload(state)["weights"]
            model_bytes = encode_blob(weight_map)
        model_hash = _sha(model_bytes)
        fitted = None
        if mode == "live":
            fitted = db.execute(
                "SELECT v.trained_until,v.available_at,v.heads_sha,a.content "
                "FROM scenario_head_versions v "
                "LEFT JOIN scenario_artifacts a ON a.sha=v.heads_sha "
                "WHERE v.hospital_id=? AND v.channel=? AND v.graph_sha=? AND v.available_at<=? "
                "ORDER BY v.available_at DESC LIMIT 1",
                (req.origin.hospital_id, scenario_channel(req), model_hash, cutoff.isoformat()),
            ).fetchone()
    provenance = {}
    if fitted is None:
        coefficients = heads()
        head_bytes = _json(coefficients).encode()
        head_hash = _sha(head_bytes)
    else:
        horizon, published, head_hash, head_bytes = fitted
        if head_bytes is None or _sha(head_bytes) != head_hash:
            raise ModelUnavailable("Registered coefficients do not match their archived artifact")
        coefficients = json.loads(head_bytes)
        check_coefficients(coefficients)
        provenance = {
            "heads_reference_graph_sha256": model_hash,
            "heads_trained_until": horizon,
            "heads_available_at": published,
        }
    next_slot = cutoff.replace(
        minute=30 * (cutoff.minute // 30), second=0, microsecond=0
    ) + timedelta(minutes=30)
    model = load_net(weight_map)
    record = None
    if mode == "live" and (req.shift_plan or retry_key):
        validate_scenario_heads(req, coefficients)
        # Bind the delivery key and its initial comparator in the same short transaction.
        # A timely retry can resume with the same packet after an interrupted calculation.
        with closing(world.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cached = _cached(db, fid, packet_hash)
            if cached is not None:
                return cached
            if retry_key:
                db.execute(
                    "INSERT OR IGNORE INTO scenario_pending_keys VALUES(?,?)", (fid, packet_hash)
                )
            if req.shift_plan:
                record = _record_shift(db, req, received)
    result = explore(
        req,
        model,
        version,
        coefficients,
        residuals=residuals,
        next_action_minute=(next_slot - cutoff).total_seconds() / 60 if mode == "live" else None,
    )
    # Missing leads in a partial historical receipt are NaN in memory and null in JSON.
    history = []
    for residual in residuals:
        values = residual.astype(object)
        values[np.isnan(residual)] = None
        history.append(values.tolist())
    calibration_bytes = _json(
        {
            "method": "scenario_intervals_v1",
            "residuals": history,
            **(
                {"resource_learning": result["resource_learning"]["model"]}
                if "resource_learning" in result
                else {}
            ),
            **(
                {
                    "delay_learning": {
                        k: result["delay_learning"][k] for k in ("method", "slot_bins", "resources")
                    }
                }
                if "delay_learning" in result
                else {}
            ),
        }
    ).encode()
    calibration_hash = _sha(calibration_bytes)

    with closing(world.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        cached = _cached(db, fid, packet_hash)
        if cached is not None:
            return cached
        for sha, blob in (
            (model_hash, model_bytes),
            (head_hash, head_bytes),
            (calibration_hash, calibration_bytes),
        ):
            _store_artifact(db, sha, blob)
        ready_at = instant(clock())
        if ready_at < received:
            raise ValueError("Server clock regressed during scenario calculation")
        issued_at = ready_at if mode == "live" else cutoff
        last_target = cutoff + timedelta(hours=req.horizon_hours)
        for plan in result["plans"]:
            if req.shift_plan is not None:
                on_schedule = plan["id"] == "no_op" or issued_at < req.shift_plan.start_at
            else:
                controls = OperationalControls.from_issued(plan)
                on_schedule = all(start >= issued_at for start in req.control_starts(controls))
            executable = issued_at < last_target and on_schedule
            plan["executable_at_issue"] = executable
            plan["available_to_recommend"] = (
                executable
                and req.shared_resources is None
                and not plan["requires_unit_review"]
                and not plan.get("benefit_unconfirmed", False)
            )
        on_time = [p for p in result["plans"] if p["executable_at_issue"]]
        result["selected_at_decision"] = result["selected_plan"]
        result["review_plan_at_decision"] = result["review_plan_id"]
        if req.shared_resources:
            result["selected_plan"], result["review_plan_id"] = "no_op", None
            needs_review = False
        elif req.shift_plan is not None:
            review = result["shift_plan"]
            status_at_issue = shift_status(
                req.shift_plan, review["nominal"], review["delayed"], issued_at
            )
            review.update(status=status_at_issue, live_record=record)
            if issued_at >= req.shift_plan.start_at:
                review["rule_plan_id"] = "no_op"
            supported = status_at_issue == "change_supported"
            result["selected_plan"] = "shift-change" if supported else "no_op"
            change = next(p for p in result["plans"] if p["id"] == "shift-change")
            change["available_to_recommend"] = supported
            needs_review = status_at_issue == "confirm_transport"
        else:
            result["selected_plan"], result["review_plan_id"] = select_plans(on_time)
            needs_review = result["review_plan_id"] is not None
        status = "review_required" if needs_review else "ready"
        result.update(
            action_reference_at=cutoff.isoformat(),
            recommendation_status="comparison_only"
            if req.shared_resources
            else status
            if on_time
            else "elapsed_horizon",
            forecast_id=fid,
            hospital_id=req.origin.hospital_id,
            mode=mode,
            decision_at=cutoff.isoformat(),
            issued_at=issued_at.isoformat(),
            delivered_at=ready_at.isoformat(),
            recorded_at=ready_at.isoformat(),
            knowledge_at=cutoff.isoformat(),
            packet_reference_at=anchor.isoformat(),
            observations_available_at=req.origin.history[-1].available_at.isoformat(),
            bulletin_coverage_ends_at=(anchor + timedelta(hours=req.horizon_hours)).isoformat(),
            thresholds={u: t.model_dump(mode="json") for u, t in req.thresholds.items()},
            limits=[
                [
                    req.thresholds[w.id].queue_patients,
                    req.thresholds[w.id].occupied_fraction * w.beds,
                    req.thresholds[w.id].outstanding_nursing_minutes,
                ]
                for w in req.origin.wards
            ],
            input_sha256=packet_hash,
            graph_available_at=trained_at,
            graph_sha256=model_hash,
            heads_sha256=head_hash,
            calibration_sha256=calibration_hash,
            bundle_id=bundle_id(model_hash, head_hash, calibration_hash),
            **provenance,
        )
        # Replays never become the operational reference that authorises a desk write.
        result.update(reference_scope=None, reference_key=None, reference_revision=None)
        if mode == "live":
            result["reference_input_sha256"] = _sha(
                _source_json({**source, "flow_readout": result["flow_readout"]}).encode()
            )
            result["reference_scope"] = reference.scope_of(result)
            result["reference_key"] = reference.key_of(result["reference_scope"])
            result["reference_revision"] = reference.advance(
                db, result["reference_key"], cutoff, reference.content_sha(result), fid
            )
        db.execute(
            "INSERT INTO scenario_issues VALUES(?,?,?,?,?,?,?)",
            (
                fid,
                packet_hash,
                _json(source),
                _json(req.model_dump(mode="json")),
                model_hash,
                head_hash,
                _json(result),
            ),
        )
        if retry_key:
            db.execute("DELETE FROM scenario_pending_keys WHERE id=?", (fid,))
        return result
