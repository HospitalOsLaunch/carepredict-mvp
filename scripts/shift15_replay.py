"""Replay a synthetic review journal in receipt order, without evaluator futures."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from scripts.shift15_bank import key
from scripts.shift15_experiment import digest, load
from scripts.shift15_policy import Planner, Row
from scripts.shift15_world import request


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Stock(Closed):
    waiting: int = Field(ge=0)
    occupied: int = Field(ge=0)
    backlog_minutes: float = Field(ge=0)
    blocked: int = Field(ge=0)


class Reading(Closed):
    ended_at: AwareDatetime
    received_at: AwareDatetime
    units: dict[str, Stock]


class Review(Closed):
    at: AwareDatetime
    suspended: bool
    alerts: list[str]
    receipts: list[Reading]


class Journal(Closed):
    site: int
    origin_key: str
    bank_sha256: str
    horizon: Literal["H4", "H8"]
    reviews: list[Review] = Field(min_length=1, max_length=16)


def replay(planner: Planner, journal: Journal) -> Row:
    req = request(journal.site)
    if key(req, planner.plans) != journal.origin_key:
        raise ValueError("Journal origin or action menu mismatch")
    origin = req.origin.at
    end = 8 if journal.horizon == "H4" else 16
    if len(journal.reviews) > end:
        raise ValueError("Review after horizon")
    half = timedelta(minutes=30)
    known: dict[datetime, list[list[float]]] = {}
    alerts: set[str] = set()
    trace = []
    current = 0
    for t, r in enumerate(journal.reviews):
        if r.at != origin + t * half or not set(r.alerts) <= set(planner.units):
            raise ValueError("Nonconsecutive clock or unknown alert")
        alerts.update(r.alerts)
        for batch in r.receipts:
            at = batch.ended_at
            if (
                at in known
                or at <= origin
                or (at - origin) % half
                or not at <= batch.received_at <= r.at
                or batch.received_at <= r.at - half
                or set(batch.units) != set(planner.units)
            ):
                raise ValueError("Duplicate, incomplete or mistimed receipt")
            values = []
            for ward in req.origin.wards:
                s = batch.units[ward.id]
                if s.occupied + s.blocked > ward.beds:
                    raise ValueError("Exceeded physical bed count")
                values.append(
                    [float(s.waiting), float(s.occupied), s.backlog_minutes, float(s.blocked)]
                )
            known[at] = values
        observed = (
            np.asarray([known[origin + i * half] for i in range(1, t + 1)])
            if len(known) == t
            else None
        )
        decision = planner.review("adaptive", end, t, current, observed, suspended=r.suspended)
        current = decision["index"]
        alerts.update(decision["alerts"])
        trace.append({**decision, "at": r.at.isoformat(), "cumulative_alerts": sorted(alerts)})
    return {
        "G2": "NO_GO",
        "scope": "synthetic_replay",
        "execute": False,
        "site": journal.site,
        "origin_key": journal.origin_key,
        "bank_sha256": journal.bank_sha256,
        "horizon": journal.horizon,
        "trace": trace,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args()
    journal = Journal.model_validate_json(args.journal.read_bytes())
    if digest(args.bank / f"{journal.site}.npz") != journal.bank_sha256:
        raise ValueError("Journal forecast bank mismatch")
    result = replay(load(args.bank, journal.site), journal)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
