"""Optional exploratory sign-change hold for the current factual maintenance shift."""

from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts import shift14_direction as direction
from scripts.adaptive_replay import read
from scripts.intrashift_stream import STEP, VERSION, Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.selection_snapshots import sha
from scripts.shift14_decision import compare, observe, present, validate
from scripts.shift14_plans import simulate_menu

Row = dict[str, Any]


def prefix(stream: Stream, origin: ScenarioRequest, at: datetime) -> Array:
    """Match the exact received and scored maintenance prefix, including receipt gaps."""
    site = origin.origin.hospital_id
    start = origin.origin.at
    if at < start or at > start + origin.steps * STEP:
        raise ValueError("Decision outside factual shift")
    packet = origin.model_dump_json().encode() + b"no_op"
    digest = sha256(packet)
    record = stream.db.execute(
        "SELECT id,packet FROM stream_shifts WHERE version=? AND bundle=? AND site=? AND start=?",
        (VERSION, stream.models.key, site, stamp(start)),
    ).fetchone()
    if record is not None and record[1] != digest.hexdigest():
        raise ValueError("Require the original factual maintenance request")
    rows = (
        stream.db.execute(
            "SELECT idx,payload FROM stream_rows WHERE shift=? AND recorded<=? ORDER BY idx",
            (record[0], stamp(at)),
        ).fetchall()
        if record
        else []
    )
    evidence = [e for e in stream.intervals(site, at) if e.start >= start]
    result: list[Array] = []
    for i, payload in rows:
        if i != len(result):
            break
        digest.update(payload)
        if (
            i >= len(evidence)
            or evidence[i].source != digest.hexdigest()
            or evidence[i].start != start + i * STEP
            or evidence[i].end > at
        ):
            raise ValueError("Unverified receipt history")
        result.append(np.frombuffer(payload, dtype="<f8").reshape(-1, 8))
    if len(result) != len(evidence):
        raise ValueError("Missing validated observations")
    return np.stack(result) if result else np.empty((0, len(origin.origin.wards), 8))


def guard(row: Row, score: float, threshold: float, n: int) -> Row:
    """Only add a hold. Never release an original alert or change an option's risk."""
    if not np.isfinite([score, threshold]).all() or min(score, threshold, n) < 0:
        raise ValueError("Invalid directional evidence")
    result = deepcopy(row)
    state = result["monitor"]
    alarm = n > 0 and score > threshold
    if n == 0 and not state["withhold"]:
        raise ValueError("No current evidence for a supported decision")
    state["directional"] = {
        "score": score if n else None,
        "threshold": threshold,
        "intervals": n,
        "alarm": alarm,
        "scope": "exploratory_sign_reversal_only",
    }
    if alarm:
        state["withhold"] = True
        state["reasons"].append("possible_sign_reversal")
        for b in result["horizons"].values():
            b["review"] = "no_op"
    return result


def watch(
    models: Models,
    ledger: Path,
    origin: ScenarioRequest,
    req: ScenarioRequest,
    calibration: Path,
    thresholds: Path,
) -> Row:
    cal = read(calibration)
    validate(cal, models, req)
    config = read(thresholds)
    if (
        config["scope"] != "exploratory_detection_only"
        or config["bundle"] != models.key
        or config["source_sha256"] != sha(Path(direction.__file__).read_bytes())
        or config["thresholds"]["original"] != cal["monitor"]["threshold"]
        or origin.origin.hospital_id != req.origin.hospital_id
        or [u.id for u in origin.origin.wards] != [u.id for u in req.origin.wards]
    ):
        raise ValueError("Incompatible site, direction monitor or model")
    with closing(Stream(ledger, models)) as stream:
        rev = stream.db.execute("PRAGMA data_version").fetchone()
        info, signal = observe(stream, req)
        x = prefix(stream, origin, req.origin.at)
        if rev != stream.db.execute("PRAGMA data_version").fetchone():
            raise ValueError("Concurrent update during decision")
    value = direction.directional_score(models, origin, x)
    arrays = simulate_menu(req, models)
    original = compare(req, info, signal, arrays, cal)
    guarded = guard(original, value, config["thresholds"]["directional"], len(x))
    result = present(guarded, arrays)
    result.update(
        calibration_sha256=sha(dump(cal)),
        direction_sha256=sha(dump(config)),
        request_sha256=info["request_sha256"],
        evidence_sha256=info["evidence_sha256"],
    )
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "ledger", "origin", "request", "calibration", "thresholds"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    answer = watch(
        Models.open(args.models),
        args.ledger,
        ScenarioRequest.model_validate_json(args.origin.read_bytes()),
        ScenarioRequest.model_validate_json(args.request.read_bytes()),
        args.calibration,
        args.thresholds,
    )
    print(dump(answer).decode(), end="")
