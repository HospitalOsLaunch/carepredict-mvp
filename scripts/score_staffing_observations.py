"""Score recorded shadow forecasts against revision-aware, hourly IDE outcomes (JSONL)."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def instant(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Timestamps must include their UTC offset")
    return result


def score(journal: Path, outcomes: Iterable[dict[str, Any]], as_of: datetime) -> dict[str, Any]:
    if as_of.utcoffset() is None:
        raise ValueError("Evaluation time must include its UTC offset")
    latest: dict[tuple[str, datetime], tuple[datetime, bool, float]] = {}
    for row in outcomes:
        start, available = instant(row["start"]), instant(row["available_at"])
        if available < start + timedelta(hours=1):
            raise ValueError("An hourly outcome cannot be final before the end of the hour")
        if available > as_of:
            continue
        n, kept = row["observed_uncovered_minutes"], row["baseline_maintained"]
        if type(n) not in (int, float) or not math.isfinite(n) or n < 0 or type(kept) is not bool:
            raise ValueError("Invalid uncovered minutes or baseline status")
        k = (row["observation_id"], start)
        previous = latest.get(k)
        if previous and previous[0] == available and previous[1:] != (kept, n):
            raise ValueError("Conflicting outcomes at the same revision time")
        if previous is None or available > previous[0]:
            latest[k] = available, kept, n

    results: dict[str, dict[str, Any]] = {}
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for (body,) in db.execute("SELECT body FROM observations"):
            obs = json.loads(body)
            if instant(obs["as_of"]) > as_of:
                continue
            counts = results.setdefault(
                obs["model_version"],
                {
                    "due": 0,
                    "missing": 0,
                    "changed_plan": 0,
                    "scored": 0,
                    "events": 0,
                    "alerts": 0,
                    "hits": 0,
                    "brier_sum": 0.0,
                    "absolute_error_sum": 0.0,
                },
            )
            for hour in obs["hours"]:
                start = instant(hour["start"])
                if start + timedelta(hours=1) > as_of:
                    continue
                counts["due"] += 1
                outcome = latest.get((obs["observation_id"], start))
                if outcome is None:
                    counts["missing"] += 1
                elif not outcome[1]:
                    counts["changed_plan"] += 1
                else:
                    n = outcome[2]
                    event = n > obs["threshold_minutes"]
                    alert = hour["probability"] >= 0.5
                    counts["events"] += int(event)
                    counts["alerts"] += int(alert)
                    counts["hits"] += int(event and alert)
                    counts["scored"] += 1
                    counts["brier_sum"] += (hour["probability"] - event) ** 2
                    counts["absolute_error_sum"] += abs(hour["expected_uncovered_minutes"] - n)
    for counts in results.values():
        count = counts["scored"]
        counts["recall"] = counts["hits"] / counts["events"] if counts["events"] else None
        counts["false_alerts"] = counts["alerts"] - counts["hits"]
        for total, metric in [("brier_sum", "brier"), ("absolute_error_sum", "mae_minutes")]:
            v = counts.pop(total)
            counts[metric] = v / count if count else None
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("outcomes", type=Path)
    parser.add_argument("--as-of", type=instant, required=True)
    args = parser.parse_args()
    with args.outcomes.open() as stream:
        print(
            json.dumps(
                score(args.journal, (json.loads(s) for s in stream if s.strip()), args.as_of),
                indent=2,
            )
        )
