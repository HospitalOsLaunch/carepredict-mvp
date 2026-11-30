"""Prospective four-arm H4 issues, isolated site stores and a frozen shadow challenger."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world import learning
from hospitalos.latent_world.learning import (
    OnlineWorld,
    decode_blob,
    encode_blob,
    load_net,
    scenario_channel,
)
from hospitalos.latent_world.scenario_archive import register_heads
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, heads
from scripts.evaluate_latent_factual_decisions import observed_frames
from scripts.evaluate_latent_issued_plans import issued
from scripts.evaluate_latent_live_risk import deliver_outcome, factual_truth, study_request
from scripts.latent_bed_turnover_data import (
    TurnoverCase,
    fit_turnover_heads,
    realized,
    shifts,
    turnover_fit_cases,
)
from scripts.replay_latent_shifts import score

ARMS = ("frozen", "adaptive", "monitored", "joint")
COHORTS = {"reproduction": range(6100, 6116), "replication": range(6200, 6216)}


@lru_cache(maxsize=1)
def training_panel() -> tuple[tuple[TurnoverCase, ...], datetime]:
    cases = tuple(turnover_fit_cases())
    last = max(req.origin.at + timedelta(hours=req.horizon_hours, minutes=2) for req, _, _ in cases)
    return cases, last


def refit_local_heads(database: Path, req: ScenarioRequest, available: datetime) -> None:
    world = OnlineWorld(database, Path(learning.__file__).with_name("synthetic_initial.pt"))
    with closing(world.db()) as db:
        _, graph_at, checkpoint = world.weights(db, req.origin.hospital_id)
    weights = decode_blob(checkpoint)["weights"]
    fingerprint = hashlib.sha256(encode_blob(weights)).hexdigest()
    panel, last = training_panel()
    inputs_at = max(last, datetime.fromisoformat(graph_at))
    if inputs_at > available:
        raise ValueError("Future graph or fit observation in recalibration")
    base = heads()
    fit = fit_turnover_heads(load_net(weights), panel, ("work_only",))
    coefficients = {**base, "turnover_readouts": {**base["turnover_readouts"], **fit}}
    register_heads(
        world,
        req.origin.hospital_id,
        scenario_channel(req),
        fingerprint,
        coefficients,
        inputs_at,
        available,
    )


def scored_window(
    archive: dict[str, Any], action: str, frames: list[dict[str, Any]]
) -> dict[str, Any]:
    truth = factual_truth(archive, action, frames)
    strict = score([archive], [truth], strict_live=True)
    if strict["scored"] != 1 or len(strict["versioned_live_windows"]) != 1:
        raise ValueError("Expected one strictly prospective factual decision")
    window: dict[str, Any] = strict["versioned_live_windows"][0]
    return window


def unit_mean_brier(window: dict[str, Any]) -> Array:
    return np.asarray(np.mean([u["brier"] for u in window["units"].values()], axis=0), dtype=float)


@dataclass
class QualificationGate:
    active: bool = False
    bundle_pair: tuple[str, str] | None = None
    pending: list[dict[str, Any]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)

    def record(self, fixed: dict[str, Any], candidate: dict[str, Any], available: datetime) -> None:
        fields = (
            "hospital_id",
            "forecast_id",
            "issued_at",
            "executed_plan_id",
            "controls_sha256",
            "input_sha256",
        )
        if any(fixed[k] != candidate[k] for k in fields) or available <= datetime.fromisoformat(
            fixed["issued_at"]
        ):
            raise ValueError("Shadow observations do not form a prospective matched pair")
        pair = (fixed["bundle_id"], candidate["bundle_id"])
        fid = fixed["forecast_id"]
        if self.bundle_pair not in (None, pair) or fid in self.seen:
            raise ValueError("Repeated decision or changed bundle in frozen shadow comparison")
        self.bundle_pair = pair
        self.seen.add(fid)
        self.pending.append(
            {
                "forecast_id": fid,
                "available_at": available.isoformat(),
                "brier_delta": (unit_mean_brier(candidate) - unit_mean_brier(fixed)).tolist(),
            }
        )

    def choose(self, at: datetime) -> dict[str, Any]:
        decision = "continue"
        evidence: list[dict[str, Any]] = []
        if len(self.pending) >= 2:
            if len(self.pending) != 2 or any(
                datetime.fromisoformat(p["available_at"]) > at for p in self.pending
            ):
                raise ValueError("The gate requires exactly two completed, available observations")
            evidence, self.pending = self.pending, []
            delta = np.mean([p["brier_delta"] for p in evidence], axis=0)
            if self.active and (delta[1] > 0 or delta.mean() > 0):
                self.active, decision = False, "rollback"
            elif not self.active and delta[1] < 0 and delta.mean() <= 0:
                self.active, decision = True, "promote"
            else:
                decision = "retain"
        return {"decision": decision, "use_candidate": self.active, "evidence": evidence}


def run_site(site: int, directory: Path) -> list[dict[str, Any]]:
    torch.set_num_threads(1)
    databases = {
        p: directory / f"{site}-{p}.sqlite" for p in ("frozen", "adaptive", "joint", "shadow")
    }
    gate = QualificationGate()
    records = []
    for i, base in enumerate(shifts(site, training=False)):
        req, action = study_request(base, i)
        plan_id = action.id if action else "no_op"
        decision = gate.choose(req.origin.at)
        if i == 2:
            # Copy after the first two factual receipts. This database only issues forecasts.
            with (
                closing(sqlite3.connect(databases["adaptive"])) as source,
                closing(sqlite3.connect(databases["shadow"])) as target,
            ):
                source.backup(target)
        archives = {
            p: issued(req, db, True, use_request_plans=True)
            for p, db in databases.items()
            if p != "shadow" or i >= 2
        }
        fixed, adaptive, joint = (archives[p] for p in ("frozen", "adaptive", "joint"))
        if fixed["model_version"] != 0 or joint["graph_sha256"] != adaptive["graph_sha256"]:
            raise ValueError("A changed or B and D received different learned graphs")
        if (
            joint["model_version"]
            and joint.get("heads_reference_graph_sha256") != joint["graph_sha256"]
        ):
            raise ValueError("Missing graph-specific recalibration")
        archives["monitored"] = archives["shadow" if decision["use_candidate"] else "frozen"]
        # Governance and forecasts are fixed before generating the single shared factual outcome.
        actual = realized(req, action, 14_000_000 + site * 8 + i)
        frames = observed_frames(req, actual, timedelta(minutes=2))
        available = datetime.fromisoformat(frames[-1]["available_at"])
        if "shadow" in archives:
            gate.record(
                scored_window(fixed, plan_id, frames),
                scored_window(archives["shadow"], plan_id, frames),
                available,
            )
        for p in ("adaptive", "joint"):
            arc = archives[p]
            receipt = deliver_outcome(
                databases[p], factual_truth(arc, plan_id, frames), arc["model_version"]
            )
            if p == "joint" and receipt["graph_updated"] and i < 7:
                refit_local_heads(databases[p], req, available + timedelta(minutes=5))
        catalog: dict[str, dict[str, Any]] = {}
        for arc in archives.values():
            if (
                arc["input_sha256"] != fixed["input_sha256"]
                or arc["forecast_id"] != fixed["forecast_id"]
            ):
                raise ValueError("The four arms did not receive the same live packet")
            if catalog.setdefault(arc["bundle_id"], arc) != arc:
                raise ValueError("A bundle issued two different archives for the same packet")
        records.append(
            {
                "site": site,
                "shift": i,
                "beds": [w.beds for w in req.origin.wards],
                "executed": plan_id,
                "arms": {p: v["bundle_id"] for p, v in archives.items()},
                "gate": decision,
                "archives": catalog,
                "frames": frames,
                "actual": actual.tolist(),
            }
        )
    return records
