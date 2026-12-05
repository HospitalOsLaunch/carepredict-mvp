"""Offline site adaptation from completed, dated factual shifts only."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.admission_residual import LIMIT, SiteCorrection, fingerprint
from hospitalos.latent_world.regime import (
    SCALES,
    VERSION,
    Estimate,
    Evidence,
    Ledger,
    Model,
    estimate,
    frontier,
    stamp,
    utc,
)
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts.latent_residual_fit import Bundle, Policy, batch, load, nll, prediction


@dataclass(frozen=True)
class Decision:
    policy: Policy
    estimate: Estimate
    bundle: str
    model: Model
    site: str
    at: datetime

    def replay(self, req: ScenarioRequest) -> dict[str, Any]:
        if self.site != req.origin.hospital_id or self.at != req.origin.at:
            raise ValueError("Refresh adaptation for this site and decision")
        result = self.policy.replay(req)
        result["engine_revision"] += "+" + VERSION
        result["site_adaptation"] = {
            "method": VERSION,
            "model": self.model,
            "bundle": self.bundle,
            "site": self.site,
            "at": stamp(self.at),
            "scales": SCALES,
            **asdict(self.estimate),
        }
        rows = sorted(result["plans"], key=lambda p: p["id"] != "no_op")
        costs = np.stack([wait_by_unit(req, np.asarray(p["mean"])) for p in rows])
        result["unit_tradeoffs"] = {
            "fallback": "no_op",
            "pareto": frontier([p["id"] for p in rows], costs),
            "plans": [
                {
                    "id": p["id"],
                    "total_change": float(delta.sum()),
                    "worst_unit_change": float(delta.max()),
                    "change_by_unit": dict(zip(result["unit_ids"], delta.tolist(), strict=True)),
                    "requires_unit_review": p["requires_unit_review"],
                }
                for p, delta in zip(rows, costs - costs[0], strict=True)
            ],
        }
        return result


@dataclass(frozen=True)
class Models:
    bundle: Bundle
    key: str

    @classmethod
    def open(cls, folder: Path) -> Models:
        manifest = json.loads((folder / "manifest.json").read_bytes())
        return cls(load(folder), manifest["sha256"])

    def physical(self) -> Policy:
        return Policy(self.bundle.base, self.bundle.weights)

    def policy(self, req: ScenarioRequest, model: Model, scale: float, name: str) -> Policy:
        if req.origin.at < self.bundle.available_at or scale not in SCALES:
            raise ValueError("Unavailable model or unsupported scale")
        correction = SiteCorrection(
            self.bundle.base,
            fingerprint(self.bundle.weights),
            req.origin.hospital_id,
            req.origin.at,
            name,
            self.bundle.nets[{"graph": "graph-510", "linear": "linear"}[model]],
            scale,
            decision_at=req.origin.at,
        )
        return Policy(self.bundle.base, self.bundle.weights, correction)

    @torch.no_grad()
    def evidence(
        self,
        req: ScenarioRequest,
        path: Array,
        *,
        executed: str,
        released: datetime,
        recorded: datetime,
    ) -> Evidence:
        """One realized path, [time, ward, channel]. Never train on the action menu."""
        start = req.origin.at
        end = start + timedelta(hours=req.horizon_hours)
        if (
            start < self.bundle.available_at
            or not req.shared_resources
            or not req.bed_turnover
            or not (utc(end) <= utc(released) <= utc(recorded))
            or path.shape != (req.steps, len(req.origin.wards), 8)
        ):
            raise ValueError("Require one completed, released and received factual trajectory")
        observed = np.asarray(path, dtype="<f8")
        b = batch(
            req, observed[None, None], self.bundle.base, self.bundle.weights, factual_plan=executed
        )
        baseline = nll(b, torch.zeros_like(b.offset)).double().sum()

        def ratios(name: str) -> tuple[float, ...]:
            delta = prediction(self.bundle.nets[name], b)
            return tuple(
                float(baseline - nll(b, (scale * delta).clamp(-LIMIT, LIMIT)).double().sum())
                for scale in SCALES
            )

        h = hashlib.sha256(req.model_dump_json().encode())
        h.update(executed.encode())
        h.update(observed.tobytes())
        return Evidence(
            req.origin.hospital_id,
            self.key,
            start,
            end,
            released,
            recorded,
            h.hexdigest(),
            int(b.trials.sum()),
            ratios("graph-510"),
            ratios("linear"),
        )

    def decide(self, ledger: Ledger, req: ScenarioRequest, model: Model = "graph") -> Decision:
        at = req.origin.at
        site = req.origin.hospital_id
        rows = ledger.as_of(site, self.key, at)
        state = estimate(rows, model, at)
        policy = self.policy(req, model, state.scale, "adaptive-" + model)
        return Decision(policy, state, self.key, model, site, at)
