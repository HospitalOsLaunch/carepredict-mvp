"""Forecast training and durable, idempotent, prospective updates from issued forecasts."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Self

import numpy as np
import torch
from pydantic import Field, model_validator
from torch import Tensor

from hospitalos.operational.contract import Closed, Identifier, instant

from .contract import ForecastRequest, physical, tensors
from .model import STEPS, GraphWorld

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
    return torch.load(io.BytesIO(b), map_location="cpu", weights_only=True)


def load_net(state: dict[str, Tensor]) -> GraphWorld:
    model = GraphWorld()
    model.load_state_dict(state)
    return model.eval()


def conformity(pred: Tensor, target: Tensor) -> Tensor:
    # Use one prespecified ward per origin, separately for every horizon and target.
    # Shared site characteristics can correlate origins; report empirical coverage.
    errs = (pred - target).abs()[:, :, 0]
    rank = min(len(errs), int(np.ceil((len(errs) + 1) * 0.9)))
    return errs.sort(dim=0).values[rank - 1]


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


class OnlineWorld:
    """Local research store. Transactions serialize issuance and completed-outcome updates."""

    def __init__(self, path: Path, checkpoint: Path):
        self.path = path
        raw = checkpoint.read_bytes()
        artifact = hashlib.sha256(raw).hexdigest()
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
                "CREATE TABLE IF NOT EXISTS scenario_issues(id TEXT PRIMARY KEY, "
                "input_hash TEXT NOT NULL, "
                "packet TEXT NOT NULL, effective_request TEXT NOT NULL, graph_sha TEXT NOT NULL, "
                "heads_sha TEXT NOT NULL, result TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS previous_graphs(hospital_id TEXT, version INTEGER, "
                "cutoff TEXT NOT NULL, weights BLOB NOT NULL, PRIMARY KEY(hospital_id,version))"
            )
            initial = decode_blob(raw)
            db.execute(
                "INSERT OR IGNORE INTO model VALUES(1,?,0,?,?)",
                (artifact, initial["trained_until"], raw),
            )
            if db.execute("SELECT artifact FROM model").fetchone()[0] != artifact:
                raise ValueError("Persistent database belongs to another initial checkpoint")

    def db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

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
        return load_net(decode_blob(blob)["weights"]), version

    def forecast(self, req: ForecastRequest, issued_at: datetime) -> dict[str, Any]:
        issued_at = instant(issued_at)
        if issued_at < req.origin.at:
            raise ValueError("Origin is in the future")
        key = self.canonical(req)
        family = hashlib.sha256(
            f"{req.origin.hospital_id}|{req.origin.at.isoformat()}".encode()
        ).hexdigest()
        fid = hashlib.sha256(key.encode()).hexdigest()
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cached = db.execute("SELECT result FROM issued WHERE id=?", (fid,)).fetchone()
            if cached:
                frozen: dict[str, Any] = json.loads(cached[0])
                return frozen
            version, cutoff, blob = self.weights(db, req.origin.hospital_id)
            if req.origin.at < datetime.fromisoformat(cutoff):
                raise ValueError("New origin precedes the model's available observations")
            payload = decode_blob(blob)
            net = load_net(payload["weights"])
            x, bounds = tensors(req)
            with torch.no_grad():
                estimate = net(*x, bounds)
                intervals = payload["bands"][None, :, None, :]
                beds = torch.tensor([[w.beds for w in req.origin.wards]])
                pred = physical(estimate, beds)[0]
                lo = physical((estimate - intervals).clamp_min(0), beds)[0]
                hi = physical(estimate + intervals, beds)[0]
                hi[:, :, 1] = torch.minimum(hi[:, :, 1], beds)
            if not all(torch.isfinite(t).all() for t in (pred, lo, hi)):
                raise ValueError("Scale of input is outside the numeric domain of the model")
            result = {
                "forecast_id": fid,
                "issued_at": issued_at.isoformat(),
                "model_version": version,
                "interval_source": "initial_synthetic_validation",
                "unit_ids": [w.id for w in req.origin.wards],
                "minutes": list(range(30, 241, 30)),
                "targets": ["waiting", "occupied", "nursing_backlog_minutes"],
                "mean": pred.tolist(),
                "lower90": lo.tolist(),
                "upper90": hi.tolist(),
            }
            db.execute(
                "INSERT INTO issued VALUES(?,?,?,?,?,NULL)",
                (fid, req.origin.at.isoformat(), family, key, json.dumps(result)),
            )
            return result

    def update(self, label: Realization, received: datetime) -> int:
        now = instant(received)
        if label.available_at > now:
            raise ValueError("Outcome unavailable at receipt time")
        canonical = self.canonical(label)
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT request,receipt,family,result FROM issued WHERE id=?", (label.forecast_id,)
            ).fetchone()
            if not row:
                raise ValueError("Unknown forecast identifier")
            issued_request = ForecastRequest.model_validate_json(row[0])
            if self.canonical(issued_request.origin) != self.canonical(label.executed.origin):
                raise ValueError("Executed trajectory belongs to another origin")
            # Store what was actually delivered. A partial or cancelled loan can train
            # the transition, even though the originally issued plan is kept immutable.
            version, cutoff, blob = self.weights(db, label.executed.origin.hospital_id)
            issued = datetime.fromisoformat(json.loads(row[3])["issued_at"])
            if issued >= label.executed.origin.at + timedelta(minutes=30) or now < issued:
                raise ValueError(
                    "A complete learning trajectory requires issuance before its first target"
                )
            if row[1] == canonical:
                return int(version)
            if (
                row[1]
                or db.execute(
                    "SELECT 1 FROM issued WHERE family=? AND receipt IS NOT NULL", (row[2],)
                ).fetchone()
            ):
                raise ValueError("Conflicting outcome for the same hospital and origin")
            if now < datetime.fromisoformat(cutoff):
                raise ValueError("Receipt processing clock regressed")
            payload = decode_blob(blob)
            x, bounds = tensors(label.executed)
            wards = label.executed.origin.wards
            y = torch.tensor(
                [[[r[w.id] for w in wards] for r in label.trajectory]], dtype=torch.float32
            )
            y = y / torch.tensor([[[[w.beds, w.beds, w.beds * 30] for w in wards]]])
            net = load_net(payload["weights"])
            opt = torch.optim.Adam(net.parameters(), lr=0.0004)
            if "optimizer" in payload:
                opt.load_state_dict(payload["optimizer"])
            # Replay old observed trajectories plus a fixed offline anchor after every new one.
            replay = payload.get("replay", [])
            anchors = payload["anchors"]
            for _ in range(2):
                train_batch(net, opt, x, y, bounds)
                if replay:
                    rx, ry, rb = replay[version % len(replay)]
                    train_batch(net, opt, rx, ry, rb)
                ax, ay = anchors[version % len(anchors)]
                train_batch(net, opt, ax, ay)
            payload["replay"] = (replay + [(x, y, bounds)])[-32:]
            payload["optimizer"] = opt.state_dict()
            if any(not torch.isfinite(w).all() for w in net.parameters()):
                raise ValueError("Invalid update; prior weights and training ledger are intact")
            db.execute(
                "INSERT OR IGNORE INTO previous_graphs VALUES(?,?,?,?)",
                (
                    label.executed.origin.hospital_id,
                    version,
                    cutoff,
                    encode_blob(payload["weights"]),
                ),
            )
            payload["weights"] = net.state_dict()
            db.execute(
                "INSERT INTO local_models VALUES(?,?,?,?) ON CONFLICT(hospital_id) DO UPDATE "
                "SET version=excluded.version,cutoff=excluded.cutoff,data=excluded.data",
                (
                    label.executed.origin.hospital_id,
                    version + 1,
                    now.isoformat(),
                    encode_blob(payload),
                ),
            )
            db.execute("UPDATE issued SET receipt=? WHERE id=?", (canonical, label.forecast_id))
            return int(version + 1)
