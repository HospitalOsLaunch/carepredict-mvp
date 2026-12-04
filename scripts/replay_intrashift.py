"""Record dated factual intervals or compare plans on a fresh synchronized snapshot."""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, StrictInt

from hospitalos.latent_world.regime import SCALES, Estimate, Model
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.intrashift_mixture import Mixture
from scripts.intrashift_stream import Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models


class Interval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: StrictInt = Field(ge=0)
    released: AwareDatetime
    recorded: AwareDatetime
    row: list[list[FiniteFloat]]


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executed: str = Field(min_length=1)
    intervals: list[Interval] = Field(min_length=1)


def point(scale: float) -> list[float]:
    if scale not in SCALES:
        raise ValueError("Unknown scale")
    return [float(k == scale) for k in SCALES]


def weights(state: Estimate, *, mix: bool) -> list[float]:
    # Cold start uses the physical model. Once evidence exists the full mixture
    # keeps its uncertainty even when the single-scale filter would switch off.
    if not state.trials:
        return point(0)
    return list(state.posterior) if mix else point(state.scale)


def replay(
    models: Models,
    ledger: Path,
    req: ScenarioRequest,
    observation: Observation | None = None,
    *,
    model: Model = "graph",
    cadence: str = "interval",
    mix: bool = True,
    horizon: str = "H8",
) -> dict[str, Any]:
    with closing(Stream(ledger, models)) as stream:
        if observation is not None:
            rows: list[tuple[int, Array, datetime, datetime]] = [
                (i.index, np.asarray(i.row, dtype=float), i.released, i.recorded)
                for i in observation.intervals
            ]
            added = stream.append_many(req, observation.executed, rows)
            return {"site": req.origin.hospital_id, "added": added, "submitted": len(rows)}
        state = stream.as_of(req.origin.hospital_id, req.origin.at, model, cadence)
    result = Mixture(req, models).predict(weights(state, mix=mix), model, horizon)
    result["adaptation"] = asdict(state)
    result["combination"] = "mixture" if mix else "point"
    result["cold_start"] = not state.trials
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("models", "ledger", "request"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--observe", type=Path, help="Ingest observed rows from this shift")
    parser.add_argument("--model", choices=("graph", "linear"), default="graph")
    parser.add_argument("--cadence", choices=("interval", "shift"), default="interval")
    parser.add_argument("--point", action="store_true", help="Use one scale instead of mixing")
    parser.add_argument("--horizon", choices=("H4", "H8"), default="H8")
    args = parser.parse_args()
    torch.set_num_threads(1)
    req = ScenarioRequest.model_validate_json(args.request.read_bytes())
    obs = (
        Observation.model_validate(json.loads(args.observe.read_bytes())) if args.observe else None
    )
    result = replay(
        Models.open(args.models),
        args.ledger,
        req,
        obs,
        model=args.model,
        cadence=args.cadence,
        mix=not args.point,
        horizon=args.horizon,
    )
    print(dump(result).decode(), end="")
