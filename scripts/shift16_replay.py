"""Observation-only half-hour replay. This module does not call the control generator."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hospitalos.latent_world.scenarios import initial_state
from scripts.latent_bed_turnover_benchmark import check_stocks
from scripts.shift15_experiment import digest
from scripts.shift16_experiment import bundle, frozen
from scripts.shift16_menu import label
from scripts.shift16_policy import BASE, Policy, Row, decision, outlook
from scripts.shift16_world import TEST, request


class Closed(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Unit(Closed):
    waiting: int = Field(ge=0)
    occupied: int = Field(ge=0)
    workload: float = Field(ge=0)
    arrivals: int = Field(ge=0)
    admitted: int = Field(ge=0)
    exits: int = Field(ge=0)
    blocked: int = Field(ge=0)
    ready: int = Field(ge=0)


class Receipt(Closed):
    ended_at: AwareDatetime
    received_at: AwareDatetime
    wards: dict[str, Unit]


class Review(Closed):
    at: AwareDatetime
    suspended: bool
    alerts: list[str]
    receipts: list[Receipt]


class Journal(Closed):
    site: int
    origin_sha256: str
    maps_sha256: str
    end: Literal[8, 16]
    reviews: list[Review] = Field(min_length=1, max_length=16)


def origin_key(site: int) -> str:
    return hashlib.sha256(request(site).model_dump_json().encode()).hexdigest()


def replay(policy: Policy, maps: Row, log: Journal) -> Row:
    req = request(log.site)
    if (
        log.site not in TEST
        or log.origin_sha256 != origin_key(log.site)
        or policy.menu.req != req
        or len(log.reviews) > log.end
    ):
        raise ValueError("Require matching later synthetic origin and clock")
    current = BASE
    prior = 0
    known: dict[datetime, list[list[float]]] = {}
    trace = []
    alerts: set[str] = set()
    half = timedelta(minutes=30)
    origin = req.origin.at
    beds = np.array([w.beds for w in req.origin.wards])
    for t, r in enumerate(log.reviews):
        if r.at != origin + t * half or not set(r.alerts) <= set(policy.units):
            raise ValueError("Invalid review clock or external alert")
        alerts.update(r.alerts)
        for x in r.receipts:
            at = x.ended_at
            if (
                at in known
                or at <= origin
                or (at - origin) % half
                or not at <= x.received_at <= r.at
                or x.received_at <= r.at - half
                or set(x.wards) != set(policy.units)
            ):
                raise ValueError("Duplicate, incomplete or mistimed receipt")
            known[at] = [[float(v) for v in x.wards[u].model_dump().values()] for u in policy.units]
        step: Row
        if r.suspended or len(known) != t:
            step = {
                "tick": t,
                "prior": prior,
                "choice": label(current),
                "plan": current.name,
                "reason": "suspended" if r.suspended else "missing",
                "candidate": None,
                "outlook": None,
            }
        else:
            prefix = np.array(
                [known[origin + i * half] for i in range(1, t + 1)], dtype=float
            ).reshape(t, 3, 8)
            if t:
                check_stocks(beds, initial_state(req), prefix)
            models = maps[str(log.end)][str(t)]
            candidate, raw = policy.nominate("calibrated", log.end, current, prefix, prior)
            chosen, step = decision(raw, current, candidate, models["gate"])
            step["locked"] = chosen == current and not any(
                len(policy.menu.options(chosen, k, True)) > 1 for k in range(t + 1, log.end)
            )
            step["outlook"] = outlook(step, models["outlook"])
            alerts.update(step["alerts"])
            prior += int(chosen != current)
            current = chosen
        trace.append({**step, "at": r.at.isoformat(), "cumulative_alerts": sorted(alerts)})
    return {
        "scope": "synthetic_replay",
        "G2": "NO_GO",
        "execute": False,
        "site": log.site,
        "end": log.end,
        "origin_sha256": log.origin_sha256,
        "maps_sha256": log.maps_sha256,
        "trace": trace,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--maps", type=Path, required=True)
    args = parser.parse_args()
    log = Journal.model_validate_json(args.journal.read_bytes())
    if log.maps_sha256 != digest(args.maps):
        raise ValueError("Changed calibration")
    maps = frozen(args.maps)
    result = replay(Policy(request(log.site), bundle(args.models)), maps, log)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
