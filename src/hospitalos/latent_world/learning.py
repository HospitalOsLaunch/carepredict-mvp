"""Forecast training and durable, idempotent, prospective updates from issued forecasts."""

from __future__ import annotations

import hashlib
import io
import json
import pickle
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Self

import numpy as np
import torch
from pydantic import Field, model_validator
from torch import Tensor

from hospitalos.operational.contract import Closed, Identifier, instant
from services.cu_sandbox import reference

from .calibration import intervals, pressure_context, residual_history
from .contract import ForecastRequest, Origin, path_tensors, physical, tensors
from .model import STEPS, GraphWorld, ModelUnavailable
from .outcomes import ScenarioOutcome, check_grid
from .scenario_contract import (
    Candidate,
    CleaningPriority,
    ConfirmedCleaningPriority,
    OperationalControls,
    ScenarioRequest,
)

BOUNDS = tuple(range(1, 16, 2))
Pack = tuple[Tensor, ...]


def train_batch(
    net: GraphWorld,
    optimizer: torch.optim.Optimizer,
    X: Pack,
    y: Tensor,
    bounds: tuple[int, ...] = BOUNDS,
) -> float:
    optimizer.zero_grad()
    prediction = net(*X, bounds)
    # Global scaling balances errors in fractions of capacity, occupancy and care minutes.
    scales = prediction.new_tensor([1.0, 1.4, 2.5])
    loss = ((prediction - y) * scales).square().mean()
    loss.backward()
    torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
    optimizer.step()
    return float(loss.detach())


def encode_blob(obj: Any) -> bytes:
    stream = io.BytesIO()
    torch.save(obj, stream)
    return stream.getvalue()


def decode_blob(b: bytes) -> Any:
    try:
        return torch.load(io.BytesIO(b), map_location="cpu", weights_only=True)
    except (
        EOFError,
        RuntimeError,
        ValueError,
        IndexError,
        KeyError,
        pickle.UnpicklingError,
    ) as exc:
        raise ModelUnavailable("Unreadable model artifact") from exc


def model_payload(blob: bytes) -> dict[str, Any]:
    payload = decode_blob(blob)
    if not isinstance(payload, dict) or not isinstance(payload.get("weights"), dict):
        raise ModelUnavailable("Missing graph weights")
    return payload


def load_net(state: dict[str, Tensor]) -> GraphWorld:
    model = GraphWorld()
    try:
        model.load_state_dict(state)
    except (RuntimeError, TypeError) as exc:
        raise ModelUnavailable("Incompatible graph weights") from exc
    if any(not torch.isfinite(w).all() for w in model.state_dict().values()):
        raise ModelUnavailable("Non-finite graph weights")
    return model.eval()


def conformity(pred: Tensor, target: Tensor) -> Tensor:
    # Use one prespecified ward per origin, separately for every horizon and target.
    # Shared site characteristics can correlate origins; report empirical coverage.
    errs = (pred - target).abs()[:, :, 0]
    rank = min(len(errs), int(np.ceil((len(errs) + 1) * 0.9)))
    return errs.sort(dim=0).values[rank - 1]


def origin_family(origin: Origin) -> str:
    return hashlib.sha256(f"{origin.hospital_id}|{origin.at.isoformat()}".encode()).hexdigest()


def scenario_channel(req: ScenarioRequest) -> str:
    readout = req.flow_readout or "default"
    return f"scenario:{bool(req.bed_turnover)}:{bool(req.departure_bookings)}:{readout}"


def _cleaning_windows(
    origin: Origin,
    inherited: ConfirmedCleaningPriority | None,
    order: CleaningPriority | None,
) -> list[tuple[str, datetime, datetime]]:
    """Physical dispatch priorities shared by H4 and H8, including the observation gap."""
    windows = []
    if inherited:
        windows.append((inherited.unit_id, inherited.start_at, inherited.end_at))
    if order:
        windows.append(
            (
                order.unit_id,
                origin.at + timedelta(minutes=order.start_min),
                origin.at + timedelta(minutes=order.end_min),
            )
        )
    stop = origin.at + timedelta(hours=4)
    clipped = [
        (unit, max(lo, origin.observed_at), min(hi, stop))
        for unit, lo, hi in windows
        if lo < stop and hi > origin.observed_at
    ]
    bounds = sorted({t for _, lo, hi in clipped for t in (lo, hi)})
    result: list[tuple[str, datetime, datetime]] = []
    for lo, hi in pairwise(bounds):
        # A new order takes precedence over the inherited one during its own window.
        unit = next((u for u, a, b in reversed(clipped) if a <= lo < b), None)
        if unit is not None:
            if result and result[-1][0] == unit and result[-1][2] == lo:
                lo = result.pop()[1]
            result.append((unit, lo, hi))
    return result


def _recorded_cleaning(
    db: sqlite3.Connection,
    family: str,
) -> tuple[ConfirmedCleaningPriority | None, CleaningPriority | None]:
    row = db.execute(
        "SELECT f.channel,s.effective_request,s.result,f.receipt FROM factual_receipts f "
        "LEFT JOIN scenario_issues s ON s.id=f.forecast_id WHERE f.family=?",
        (family,),
    ).fetchone()
    if row is None or (row[0] != "direct" and row[1] is None):
        raise ValueError("Missing archived exposure for the overlapping follow-up")
    if row[0] == "direct":
        return None, None
    census = json.loads(row[1]).get("bed_turnover") or {}
    inherited = census.get("confirmed_priority")
    label = json.loads(row[3])
    plan_id = label.get("executed_plan_id")
    if plan_id is not None:
        arm = next(p for p in json.loads(row[2])["plans"] if p["id"] == plan_id)
        order = arm.get("cleaning_priority")
    else:
        order = (label.get("executed_exposure") or {}).get("cleaning_priority")
    return (
        ConfirmedCleaningPriority.model_validate(inherited) if inherited else None,
        CleaningPriority.model_validate(order) if order else None,
    )


def graph_training_steps(req: ScenarioRequest, controls: OperationalControls) -> int:
    """Count eligible half-hours in complete H4 blocks, including inherited exposure."""
    other = OperationalControls(
        cleaning_priority=controls.cleaning_priority,
        departure_offer_ids=controls.departure_offer_ids,
    )
    starts = req.control_starts(other)
    inherited = req.bed_turnover.confirmed_priority if req.bed_turnover else None
    if inherited is not None and inherited.end_at > req.origin.observed_at:
        starts.append(inherited.start_at)
    end = req.origin.at + timedelta(hours=req.horizon_hours)
    first = min(starts, default=end)
    if first >= end:
        return req.steps
    return STEPS if first >= req.origin.at + timedelta(hours=4) else 0


def retain_initial_regime(
    net: GraphWorld, initial: dict[str, Any], payload: dict[str, Any]
) -> float:
    # The second half of each offline anchor batch is held out from local SGD.
    retained = [(tuple(v[2:] for v in x), y[2:]) for x, y in initial["anchors"]]
    x = tuple(torch.cat(z) for z in zip(*(p[0] for p in retained), strict=True))
    y = torch.cat([p[1] for p in retained])
    with torch.no_grad():
        baseline = payload.get("retention_mae")
        if baseline is None:
            base = load_net(initial["weights"])
            baseline = (base(*x, BOUNDS) - y).abs().mean((0, 1, 2))
            payload["retention_mae"] = baseline
        proposed = {k: v.clone() for k, v in net.state_dict().items()}
        for fraction in (1.0, 0.75, 0.5, 0.25):
            if fraction < 1:
                net.load_state_dict(
                    {k: torch.lerp(initial["weights"][k], v, fraction) for k, v in proposed.items()}
                )
            if torch.all((net(*x, BOUNDS) - y).abs().mean((0, 1, 2)) <= 1.20 * baseline + 0.002):
                return fraction
        net.load_state_dict(initial["weights"])
        return 0.0


class Realization(Closed):
    forecast_id: Identifier
    executed: ForecastRequest
    # target order is waiting patients, occupied beds, outstanding nursing minutes.
    trajectory: tuple[dict[str, tuple[float, float, float]], ...] = Field(
        min_length=STEPS, max_length=STEPS
    )
    available_at: datetime

    @model_validator(mode="after")
    def coherent(self) -> Self:
        o = self.executed.origin
        if instant(self.available_at) < o.at + timedelta(hours=4):
            raise ValueError("Targets require complete four-hour follow-up")
        ids = {w.id for w in o.wards}
        for row in self.trajectory:
            if set(row) != ids or any(not np.isfinite(v).all() or min(v) < 0 for v in row.values()):
                raise ValueError("Each label must contain a finite physical observation per ward")
            if any(row[w.id][1] > w.beds for w in o.wards):
                raise ValueError("Observation exceeds the supported bed capacity")
        return self


def archived_result(raw: str, fid: str) -> dict[str, Any]:
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("forecast_id") != fid:
        raise ModelUnavailable("Archived result does not match its forecast")
    return result


class WorldArchive:
    """Read existing records without bootstrapping a model or creating a database."""

    def __init__(self, path: Path):
        self.path = path

    def db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)

    def receipt(self, fid: str) -> dict[str, Any] | None:
        with closing(self.db()) as db:
            row = db.execute(
                "SELECT result FROM factual_receipts WHERE forecast_id=?", (fid,)
            ).fetchone()
        return archived_result(row[0], fid) if row else None


class OnlineWorld(WorldArchive):
    """Local research store. Transactions serialize issuance and completed-outcome updates."""

    def __init__(self, path: Path, checkpoint: Path, *, timeout: float = 30):
        super().__init__(path)
        self.timeout = timeout
        raw = checkpoint.read_bytes()
        artifact = hashlib.sha256(raw).hexdigest()
        initial = model_payload(raw)
        if not isinstance(initial.get("trained_until"), str):
            raise ModelUnavailable("Missing checkpoint cutoff")
        try:
            instant(datetime.fromisoformat(initial["trained_until"]))
        except ValueError as exc:
            raise ModelUnavailable("Invalid checkpoint cutoff") from exc
        load_net(initial["weights"])
        with closing(self.db()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS model(id INTEGER PRIMARY KEY, artifact TEXT, "
                "version INTEGER, cutoff TEXT, data BLOB)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS issued(id TEXT PRIMARY KEY, origin TEXT, family "
                "TEXT, request TEXT, result TEXT, receipt TEXT)"
            )
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_outcome ON issued(family) WHERE "
                "receipt IS NOT NULL"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS local_models(hospital_id TEXT PRIMARY KEY, "
                "version INTEGER, cutoff TEXT, data BLOB)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS scenario_artifacts(sha TEXT PRIMARY KEY, "
                "content BLOB NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS scenario_head_versions("
                "hospital_id TEXT, channel TEXT, graph_sha TEXT, available_at TEXT, "
                "trained_until TEXT NOT NULL, heads_sha TEXT NOT NULL, "
                "PRIMARY KEY(hospital_id,channel,graph_sha,available_at))"
            )
            reference.initialize(db)
            db.execute(
                "CREATE TABLE IF NOT EXISTS scenario_issues(id TEXT PRIMARY KEY, "
                "input_hash TEXT NOT NULL, "
                "packet TEXT NOT NULL, effective_request TEXT NOT NULL, graph_sha TEXT NOT NULL, "
                "heads_sha TEXT NOT NULL, result TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS scenario_pending_keys("
                "id TEXT PRIMARY KEY, input_hash TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS shift_plan_records(id TEXT PRIMARY KEY, "
                "initial_plan TEXT NOT NULL, received_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS previous_graphs(hospital_id TEXT, version INTEGER, "
                "cutoff TEXT NOT NULL, weights BLOB NOT NULL, PRIMARY KEY(hospital_id,version))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS factual_receipts(family TEXT PRIMARY KEY, "
                "forecast_id TEXT UNIQUE NOT NULL, hospital_id TEXT NOT NULL, "
                "received_at TEXT NOT NULL, "
                "receipt TEXT NOT NULL, result TEXT NOT NULL, channel TEXT NOT NULL, errors TEXT)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS site_residuals "
                "ON factual_receipts(hospital_id,channel,received_at)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS factual_spans(family TEXT NOT NULL, "
                "steps INTEGER NOT NULL, prefix_sha TEXT NOT NULL, PRIMARY KEY(family,steps))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS factual_scope_units(origin_key TEXT NOT NULL, "
                "unit_id TEXT NOT NULL, family TEXT NOT NULL, PRIMARY KEY(origin_key,unit_id))"
            )
            db.execute(
                "INSERT OR IGNORE INTO model VALUES(1,?,0,?,?)",
                (artifact, initial["trained_until"], raw),
            )
            stored, data = db.execute("SELECT artifact,data FROM model WHERE id=1").fetchone()
            if stored != artifact or hashlib.sha256(data).hexdigest() != artifact:
                raise ModelUnavailable("Persistent database belongs to another initial checkpoint")

    def db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=self.timeout)

    @staticmethod
    def weights(db: sqlite3.Connection, hospital_id: str) -> tuple[int, str, bytes]:
        row = db.execute(
            "SELECT version,cutoff,data FROM local_models WHERE hospital_id=?", (hospital_id,)
        ).fetchone()
        if row is None:
            row = db.execute("SELECT version,cutoff,data FROM model WHERE id=1").fetchone()
        return int(row[0]), str(row[1]), bytes(row[2])

    @staticmethod
    def canonical(obj: Closed) -> str:
        return json.dumps(
            obj.model_dump(mode="json", exclude_none=True),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    def network_at(self, hospital_id: str, at: datetime) -> tuple[GraphWorld, int]:
        with closing(self.db()) as db:
            version, cutoff, blob = self.weights(db, hospital_id)
        if instant(at) < datetime.fromisoformat(cutoff):
            raise ValueError("Requested origin predates the available model version")
        return load_net(model_payload(blob)["weights"]), version

    def forecast(self, req: ForecastRequest, issued_at: datetime) -> dict[str, Any]:
        issued_at = instant(issued_at)
        if issued_at < req.origin.at:
            raise ValueError("Origin is in the future")
        key = self.canonical(req)
        family = origin_family(req.origin)
        fid = hashlib.sha256(key.encode()).hexdigest()
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cached = db.execute("SELECT result FROM issued WHERE id=?", (fid,)).fetchone()
            if cached:
                return archived_result(cached[0], fid)
            version, cutoff, blob = self.weights(db, req.origin.hospital_id)
            if req.origin.at < datetime.fromisoformat(cutoff):
                raise ValueError("New origin precedes the model's available observations")
            payload = model_payload(blob)
            net = load_net(payload["weights"])
            x, bounds = tensors(req)
            with torch.no_grad():
                estimate = net(*x, bounds)
                beds = torch.tensor([[w.beds for w in req.origin.wards]])
                pred = physical(estimate, beds)[0]
                cold = physical(payload["bands"][None, :, None, :], beds)[0]
            if not all(torch.isfinite(t).all() for t in (pred, cold)):
                raise ValueError("Scale of input is outside the numeric domain of the model")
            history = residual_history(db, req.origin, "direct")
            bands = intervals(pred.numpy(), cold.numpy(), beds[0].numpy(), history)
            result = {
                "forecast_id": fid,
                "issued_at": issued_at.isoformat(),
                "model_version": version,
                "interval_source": "local_factual_residuals"
                if history
                else "initial_synthetic_validation",
                "unit_ids": [w.id for w in req.origin.wards],
                "minutes": list(range(30, 241, 30)),
                "targets": ["waiting", "occupied", "nursing_backlog_minutes"],
                "mean": pred.tolist(),
                **bands,
            }
            db.execute(
                "INSERT INTO issued VALUES(?,?,?,?,?,NULL)",
                (fid, req.origin.at.isoformat(), family, key, json.dumps(result)),
            )
            return result

    @classmethod
    def scenario_observation(
        cls,
        req: ScenarioRequest,
        archive: dict[str, Any],
        label: ScenarioOutcome | Realization,
        issued_at: datetime,
    ) -> tuple[
        tuple[dict[str, tuple[float, float, float]], ...],
        OperationalControls,
        dict[str, Any] | None,
    ]:
        origin = req.origin
        arms = [
            p
            for p in archive["plans"]
            if p.get("executable_at_issue", p.get("available_to_recommend", False))
        ]
        if isinstance(label, ScenarioOutcome):
            if label.hospital_id != origin.hospital_id:
                raise ValueError("Execution belongs to another hospital")
            if label.bundle_id is not None and label.bundle_id != archive.get("bundle_id"):
                raise ValueError("Outcome bundle_id does not match the issued model")
            check_grid(origin.at, label.frames)
            if [f.at for f in label.frames] != [
                datetime.fromisoformat(v) for v in archive["target_times"]
            ]:
                raise ValueError("Observations do not match the sealed forecast horizon")
            rows = tuple(
                {
                    u: (float(r.waiting), float(r.occupied), r.nursing_backlog_minutes)
                    for u, r in f.wards.items()
                }
                for f in label.frames
            )
            if label.executed_exposure is None:
                arm = next((p for p in arms if p["id"] == label.executed_plan_id), None)
                if arm is None:
                    raise ValueError(
                        "Executed plan must identify an arm delivered before its start"
                    )
                return rows, OperationalControls.from_issued(arm), arm
            controls = label.executed_exposure
        else:
            if req.horizon_hours != 4 or cls.canonical(
                ScenarioRequest.canonical_origin(label.executed.origin)
            ) != cls.canonical(origin):
                raise ValueError("Executed trajectory belongs to another origin or horizon")
            rows = label.trajectory
            controls = OperationalControls(moves=label.executed.action)
            # Legacy receipts attest only nursing moves. A client that cannot
            # report cleaning or departure offers cannot distinguish these arms.
            if any(p.get("cleaning_priority") or p.get("departure_offers") for p in arms):
                raise ValueError(
                    "Ambiguous nursing-only receipt: supply executed_plan_id or executed_exposure"
                )
        # A named arm and its exact exposure share the eligibility sealed at issue.
        matched = next((p for p in arms if OperationalControls.from_issued(p) == controls), None)
        if matched is not None:
            return rows, controls, matched
        if any(OperationalControls.from_issued(p) == controls for p in archive["plans"]):
            raise ValueError("Executed plan must identify an arm delivered before its start")
        if controls.moves or controls.cleaning_priority or controls.departure_offer_ids:
            actual = Candidate(id="observed", **controls.model_dump())
            ScenarioRequest.model_validate(
                {**req.model_dump(), "shift_plan": None, "plans": [actual]}
            )
            if any(start < issued_at for start in req.control_starts(controls)):
                raise ValueError("Actual new control precedes scenario delivery")
        return rows, controls, None

    @staticmethod
    def factual_scope(db: sqlite3.Connection, origin: Origin) -> str:
        """Claim physical units at this site and instant inside the receipt transaction."""
        base = origin_family(origin)
        units = {w.id for w in origin.wards}
        existing = dict(
            db.execute("SELECT unit_id,family FROM factual_scope_units WHERE origin_key=?", (base,))
        )
        if not existing:
            # Older ledgers allowed only one scope per site and origin. Recover its
            # actual wards from the immutable receipt without rewriting that receipt.
            prior = db.execute(
                "SELECT receipt FROM factual_receipts WHERE family=? UNION ALL "
                "SELECT receipt FROM issued WHERE family=? AND receipt IS NOT NULL LIMIT 1",
                (base, base),
            ).fetchone()
            if prior:
                label = json.loads(prior[0])
                old_units = (
                    [w["id"] for w in label["executed"]["origin"]["wards"]]
                    if "executed" in label
                    else list(label["frames"][0]["wards"])
                )
                existing = dict.fromkeys(old_units, base)
                db.executemany(
                    "INSERT INTO factual_scope_units VALUES(?,?,?)",
                    [(base, u, base) for u in old_units],
                )
        claimed = {existing[u] for u in units.intersection(existing)}
        if claimed:
            family = next(iter(claimed))
            if len(claimed) == 1 and units == {u for u, f in existing.items() if f == family}:
                return str(family)
            raise ValueError("Partially overlapping ward scopes would reuse factual measurements")
        family = hashlib.sha256(json.dumps([base, sorted(units)]).encode()).hexdigest()
        db.executemany(
            "INSERT INTO factual_scope_units VALUES(?,?,?)",
            [(base, u, family) for u in sorted(units)],
        )
        return family

    @classmethod
    def register_span(
        cls,
        db: sqlite3.Connection,
        origin: Origin,
        controls: OperationalControls,
        req: ScenarioRequest | None,
        rows: tuple[dict[str, tuple[float, float, float]], ...],
    ) -> tuple[str, int]:
        # Different horizons can attest one trajectory. Fingerprint the measurements
        # and actual exposure shared by H4 and H8; an extension contributes only its tail.
        family = cls.factual_scope(db, origin)
        moves = sorted(
            (m.source, m.target, m.fte, m.start_min, min(240.0, m.end_min))
            for m in controls.moves
            if m.start_min < 240
        )
        offers = sorted(
            (b.stay_id, o.resource, o.id, o.accept_at.isoformat(), o.slot_at.isoformat())
            for b in (req.departure_bookings if req else ())
            for o in b.offers
            if o.id in controls.departure_offer_ids and o.accept_at < origin.at + timedelta(hours=4)
        )

        def fingerprint(order: CleaningPriority | None) -> str:
            cleaning = (
                (order.unit_id, order.start_min, min(240.0, order.end_min))
                if order and order.start_min < 240
                else None
            )
            prefix = [
                cls.canonical(ScenarioRequest.canonical_origin(origin)),
                moves,
                cleaning,
                offers,
                rows[:STEPS],
            ]
            return hashlib.sha256(
                json.dumps(prefix, sort_keys=True, allow_nan=False).encode()
            ).hexdigest()

        known = db.execute(
            "SELECT steps,prefix_sha FROM factual_spans WHERE family=?", (family,)
        ).fetchall()
        if any(length == len(rows) for length, _ in known):
            raise ValueError("Conflicting outcome for the same hospital and origin")
        if known:
            previous, previous_order = _recorded_cleaning(db, family)
            inherited = req.bed_turnover.confirmed_priority if req and req.bed_turnover else None
            if _cleaning_windows(
                origin, inherited, controls.cleaning_priority
            ) != _cleaning_windows(origin, previous, previous_order):
                raise ValueError("Conflicting cleaning exposure over the shared follow-up")
            # The original checksum encodes the declared order. Compare other inputs
            # against that representation, even for receipts written by earlier versions.
            if fingerprint(previous_order) != known[0][1]:
                raise ValueError("Conflicting outcome for the same hospital and origin")
        if not known and (
            db.execute(
                "SELECT 1 FROM issued WHERE family=? AND receipt IS NOT NULL", (family,)
            ).fetchone()
            or db.execute("SELECT 1 FROM factual_receipts WHERE family=?", (family,)).fetchone()
        ):
            raise ValueError("Conflicting historical outcome without a verified prefix")
        db.execute(
            "INSERT INTO factual_spans VALUES(?,?,?)",
            (family, len(rows), fingerprint(controls.cleaning_priority)),
        )
        return family, min(len(rows), int(known[0][0])) if known else 0

    @staticmethod
    def consumed_leads(db: sqlite3.Connection, family: str, channel: str) -> tuple[int, int]:
        graph = calibration = 0
        for raw, prior_channel in db.execute(
            "SELECT result,channel FROM factual_receipts WHERE family IN (?,?,?)",
            (family, f"{family}:8", f"{family}:16"),
        ):
            receipt = json.loads(raw)
            steps = 2 * receipt["horizon_hours"]
            # Older records used a single SGD update on their available suffix.
            if receipt["graph_updated"]:
                graph = max(graph, receipt.get("graph_through_lead", steps))
            if receipt["intervals_updated"] and prior_channel == channel:
                calibration = max(calibration, steps)
        return graph, calibration

    def update(self, label: Realization | ScenarioOutcome, received: datetime) -> int:
        return int(self.ingest(label, received)["model_version"])

    def ingest(self, label: Realization | ScenarioOutcome, received: datetime) -> dict[str, Any]:
        now = instant(received)
        if instant(label.available_at) > now:
            raise ValueError("Outcome unavailable at receipt time")
        canonical = self.canonical(label)
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT receipt,result FROM factual_receipts WHERE forecast_id=?",
                (label.forecast_id,),
            ).fetchone()
            if prior:
                if prior[0] != canonical:
                    raise ValueError("Conflicting outcome for the same forecast")
                return archived_result(prior[1], label.forecast_id)
            direct = db.execute(
                "SELECT request,receipt,family,result FROM issued WHERE id=?", (label.forecast_id,)
            ).fetchone()
            matched: str | None = None
            estimate = None
            scenario: ScenarioRequest | None = None
            if direct:
                if not isinstance(label, Realization):
                    raise ValueError("Direct forecasts require the executed nursing exposure")
                issued_request = ForecastRequest.model_validate_json(direct[0])
                origin = label.executed.origin
                if self.canonical(issued_request.origin) != self.canonical(origin):
                    raise ValueError("Executed trajectory belongs to another origin")
                if direct[1] == canonical:  # Receipt created before the general factual ledger.
                    return {"model_version": self.weights(db, origin.hospital_id)[0]}
                frozen = archived_result(direct[3], label.forecast_id)
                issued_at = datetime.fromisoformat(frozen["issued_at"])
                controls = OperationalControls(moves=label.executed.action)
                moves = controls.moves
                rows = label.trajectory
                graph_end = len(rows)
                channel = "direct"
                if issued_request.action == moves:
                    estimate, matched = frozen["mean"], label.forecast_id
            else:
                sc = db.execute(
                    "SELECT effective_request,result FROM scenario_issues WHERE id=?",
                    (label.forecast_id,),
                ).fetchone()
                if sc is None:
                    raise ValueError("Unknown forecast identifier")
                archive = archived_result(sc[1], label.forecast_id)
                effective = json.loads(sc[0])
                shift = effective.get("shift_plan")
                if shift is not None and "planned_unit_id" not in shift:
                    # Earlier writers dropped required nulls. Recover the declared
                    # comparator from the decision that was actually shown.
                    shift["planned_unit_id"] = archive["shift_plan"]["planned_unit_id"]
                req = ScenarioRequest.model_validate(effective)
                origin = req.origin
                scenario = req
                if archive["mode"] != "live":
                    raise ValueError("Only a live issued decision can supply a factual outcome")
                issued_at = datetime.fromisoformat(archive["delivered_at"])
                rows, controls, arm = self.scenario_observation(req, archive, label, issued_at)
                moves = controls.moves
                graph_end = graph_training_steps(req, controls)
                if arm is not None:
                    matched, estimate = arm["id"], arm["mean"]
                channel = scenario_channel(req)
            if issued_at >= origin.at + timedelta(minutes=30) or now < issued_at:
                raise ValueError(
                    "A complete learning trajectory requires issuance before its first target"
                )
            family, covered = self.register_span(db, origin, controls, scenario, rows)
            graph_start, calibration_start = self.consumed_leads(db, family, channel)
            version, cutoff, blob = self.weights(db, origin.hospital_id)
            last_receipt = db.execute(
                "SELECT MAX(received_at) FROM factual_receipts WHERE hospital_id=?",
                (origin.hospital_id,),
            ).fetchone()[0]
            if now < datetime.fromisoformat(cutoff) or (
                last_receipt and now < datetime.fromisoformat(last_receipt)
            ):
                raise ValueError("Receipt processing clock regressed")
            wards = origin.wards
            if any(
                set(row) != {w.id for w in wards} or any(row[w.id][1] > w.beds for w in wards)
                for row in rows
            ):
                raise ValueError("Require one physical observation within capacity for every ward")
            actual = np.asarray([[r[w.id] for w in wards] for r in rows])
            scales = np.asarray([[w.beds, w.beds, 30 * w.beds] for w in wards])
            errors = None
            if estimate is not None and calibration_start < len(rows):
                residual = np.abs(np.asarray(estimate)[:, :, :3] - actual) / scales
                errors = json.dumps(
                    {
                        "context": pressure_context(origin),
                        "first_lead": 0,
                        "errors": residual.tolist(),
                    },
                    allow_nan=False,
                )
            # Use the same H4 batches in chronological order regardless of which
            # envelope arrived first. A later non-nursing action cannot erase its prefix.
            for start in range(graph_start, graph_end, STEPS):
                stop = min(start + STEPS, graph_end)
                if start != graph_start:
                    version, cutoff, blob = self.weights(db, origin.hospital_id)
                y = torch.as_tensor(actual[start:stop] / scales, dtype=torch.float32).unsqueeze(0)
                grid = tuple(origin.lag_minutes + 30.0 * k for k in range(1, stop + 1))
                x, bounds = path_tensors(origin, moves, grid)
                self.adapt(
                    db, origin.hospital_id, version, cutoff, blob, now, x, bounds[start:stop], y
                )
                version += 1
            result = {
                "model_version": version,
                "graph_updated": graph_start < graph_end,
                "graph_through_lead": max(graph_start, graph_end),
                "intervals_updated": errors is not None,
                "executed_arm": matched,
                "forecast_id": label.forecast_id,
                "horizon_hours": len(rows) // 2,
                "new_half_hours": len(rows) - covered,
            }
            if scenario is not None:
                result["bundle_id"] = archive.get("bundle_id")
                result["issued_model_version"] = archive["model_version"]
            db.execute(
                "INSERT INTO factual_receipts VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"{family}:{len(rows)}" if covered else family,
                    label.forecast_id,
                    origin.hospital_id,
                    now.isoformat(),
                    canonical,
                    json.dumps(result),
                    channel,
                    errors,
                ),
            )
            if direct:
                db.execute(
                    "UPDATE issued SET family=?,receipt=? WHERE id=?",
                    (family, canonical, label.forecast_id),
                )
            return result

    @staticmethod
    def adapt(
        db: sqlite3.Connection,
        site: str,
        version: int,
        cutoff: str,
        blob: bytes,
        now: datetime,
        x: Pack,
        bounds: tuple[int, ...],
        y: Tensor,
    ) -> None:
        payload = model_payload(blob)
        initial = model_payload(db.execute("SELECT data FROM model WHERE id=1").fetchone()[0])
        net = load_net(payload["weights"])
        opt = torch.optim.Adam(net.parameters(), lr=0.0004)
        if "optimizer" in payload:
            opt.load_state_dict(payload["optimizer"])
        replay = payload.get("replay", [])
        anchors = payload["anchors"]
        for _ in range(2):
            train_batch(net, opt, x, y, bounds)
            if replay:
                rx, ry, rb = replay[version % len(replay)]
                train_batch(net, opt, rx, ry, rb)
            ax, ay = anchors[version % len(anchors)]
            train_batch(net, opt, tuple(v[:2] for v in ax), ay[:2])
        if any(not torch.isfinite(w).all() for w in net.parameters()):
            raise ValueError("Invalid numeric model update")
        fraction = retain_initial_regime(net, initial, payload)
        if fraction == 1.0:
            payload["optimizer"] = opt.state_dict()
        else:
            payload.pop("optimizer", None)
        payload["retention_fraction"] = fraction
        payload["replay"] = (replay + [(x, y, bounds)])[-32:]
        db.execute(
            "INSERT OR IGNORE INTO previous_graphs VALUES(?,?,?,?)",
            (site, version, cutoff, encode_blob(payload["weights"])),
        )
        payload["weights"] = net.state_dict()
        db.execute(
            "INSERT INTO local_models VALUES(?,?,?,?) ON CONFLICT(hospital_id) DO UPDATE "
            "SET version=excluded.version,cutoff=excluded.cutoff,data=excluded.data",
            (site, version + 1, now.isoformat(), encode_blob(payload)),
        )
