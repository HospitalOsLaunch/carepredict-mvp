"""Offline as-of plan comparison with a frozen, horizon-specific selection artifact."""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import torch

from hospitalos.latent_world.regime import stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts import selection_gate as gate
from scripts import selection_risk as risk
from scripts.intrashift_stream import Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import Observation, replay
from scripts.selection_pool import EXPERTS, FEATURES, Pool
from scripts.selection_snapshots import sha, source_files

Row = dict[str, Any]
HORIZONS = ("H4", "H8")
REFERENCE = {"H4": "physical", "H8": "linear"}
VERSION = "adaptive-selection-v1"


def code() -> dict[str, str]:
    result = source_files()
    for name in ("selection_gate", "selection_risk", "adaptive_replay"):
        p = Path(__file__).with_name(name + ".py")
        result["scripts/" + p.name] = sha(p.read_bytes())
    return result


def envelope(data: Row) -> Row:
    return {"sha256": sha(dump(data)), "data": data}


def read(file: Path) -> Row:
    packet = json.loads(file.read_bytes())
    if set(packet) != {"sha256", "data"} or packet["sha256"] != sha(dump(packet["data"])):
        raise ValueError("Damaged research artifact")
    result: Row = packet["data"]
    return result


def freeze(path: Path, obj: Row) -> None:
    payload = dump(envelope(obj))
    if path.exists():
        if path.read_bytes() != payload:
            raise ValueError("Changed artifact. Use a fresh experiment directory")
    else:
        with path.open("xb") as f:
            f.write(payload)


def load_selector(file: Path, models: Models) -> Row:
    result = read(file)
    if (
        result["version"] != VERSION
        or result["scope"] != "synthetic_development"
        or result["bundle"] != models.key
        or result["sources"] != code()
        or set(result["gates"]) != set(HORIZONS)
        or set(result["calibration"]) != set(HORIZONS)
        or result["experts"] != list(EXPERTS)
        or datetime.fromisoformat(result["trained_at"])
        >= datetime.fromisoformat(result["available_at"])
    ):
        raise ValueError("Incompatible selector or calibration")
    return result


def validate_snapshot(req: ScenarioRequest, selector: Row) -> None:
    if req.origin.at < datetime.fromisoformat(selector["available_at"]):
        raise ValueError("Calibration was unavailable at the decision")
    if len(req.origin.wards) != 3 or req.samples != 32 or req.horizon_hours != 8:
        raise ValueError("Calibration requires the studied three-ward, 32-draw H8 contract")


def decide(
    pool: Pool, selector: Row, h: str, *, only: str | None = None, details: bool = False
) -> Row:
    info = pool.info
    if (
        info["bundle"] != selector["bundle"]
        or h not in HORIZONS
        or datetime.fromisoformat(info["at"]) < datetime.fromisoformat(selector["available_at"])
        or (only is not None and only not in gate.ARMS)
    ):
        raise ValueError("Incompatible site snapshot, method or decision date")
    view = pool.view(h)
    if len(view.units) != 3 or view.samples != 32:
        raise ValueError("Calibration requires three units and 32 draws")
    gates = selector["gates"][h]
    cold = bool(info["cold_start"])
    weights = gate.policies(gates, view, cold=cold)
    arms = {}
    for name, w in weights.items():
        if only is not None and name != only:
            continue
        raw = view.predict(w, details=details)
        if cold:
            # The calibration population has local evidence. Do not display its
            # probabilities or intervals on a forced physical fallback.
            cal = {
                "status": "unavailable_without_local_history",
                "choice": raw["choice"],
                "abstain": True,
                "screen_choice": "no_op",
                "selected_plan": "no_op",
                "recommendation_status": "comparison_only",
                "reasons": ["cold_start"],
                "flagged": raw["flagged"],
                "requires_review": bool(raw["flagged"][raw["plans"].index(raw["choice"])]),
            }
        else:
            cal = risk.apply(selector["calibration"][h][name], raw)
        arms[name] = {"weights": w, "forecast": raw, "calibrated": cal}
    return {
        "features": dict(zip(FEATURES, view.features.tolist(), strict=True)),
        "explanation": {"applied": False, "reason": "cold_start"}
        if cold
        else gate.explain(gates["adaptive"], view.features, adaptive=True),
        "arms": arms,
    }


def issue(
    models: Models,
    selector_file: Path,
    ledger: Path,
    req: ScenarioRequest,
    horizon: str = "H8",
    method: str = "adaptive",
) -> Row:
    selector = load_selector(selector_file, models)
    validate_snapshot(req, selector)
    with closing(Stream(ledger, models)) as stream:
        pool = Pool(req, models, stream)
    result = decide(pool, selector, horizon, only=method, details=True)
    return {
        "scope": "synthetic_development",
        "recommendation_status": "comparison_only",
        "selected_plan": "no_op",
        "G2": "NO_GO",
        "site": req.origin.hospital_id,
        "at": stamp(req.origin.at),
        "method": method,
        "horizon": horizon,
        "selector_sha256": sha(dump(selector)),
        "available_at": selector["available_at"],
        "snapshot": pool.info,
        "expert_order": list(EXPERTS),
        "adaptive_weights_explanation": result["explanation"],
        **result["arms"][method],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("models", "ledger", "request"):
        parser.add_argument("--" + key, type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--observe", type=Path, help="Append dated factual intervals")
    action.add_argument(
        "--selector", type=Path, help="Issue a comparison from the historical ledger"
    )
    parser.add_argument("--horizon", choices=HORIZONS, default="H8")
    parser.add_argument("--method", choices=gate.ARMS, default="adaptive")
    args = parser.parse_args()
    torch.set_num_threads(1)
    models = Models.open(args.models)
    req = ScenarioRequest.model_validate_json(args.request.read_bytes())
    if args.observe:
        output = replay(
            models, args.ledger, req, Observation.model_validate_json(args.observe.read_bytes())
        )
    else:
        output = issue(models, args.selector, args.ledger, req, args.horizon, args.method)
    print(dump(output).decode(), end="")
