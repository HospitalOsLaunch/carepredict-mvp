"""Historical overflow at Québec EDs, using one archived predictor version per issue."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import subprocess
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

TZ = ZoneInfo("America/Toronto")
FINAL = "5627c1c5119faacb2f6c094dedf148c7d5c3013c"
DATA = "data/er-hourly.csv"
HOUR = timedelta(hours=1)
Series = dict[int, float]
Counts = dict[Any, np.ndarray]


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def versions(repo: Path) -> dict[str, tuple[str, datetime]]:
    rows = git(repo, "log", "--first-parent", "--format=%H %cI", FINAL, "--", DATA)
    versions_by_date = {}
    for line in reversed(rows.decode().splitlines()):
        sha, raw = line.split()
        stamp = datetime.fromisoformat(raw).astimezone(UTC)
        versions_by_date[stamp.date().isoformat()] = sha, stamp
    return versions_by_date


def snapshot(repo: Path, sha: str) -> tuple[dict[str, Series], dict[str, str]]:
    raw = git(repo, "show", f"{sha}:{DATA}")
    clock: dict[str, int | None] = {}
    observations: dict[str, Series] = {}
    region: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        uid = row["facility_id"]
        region[uid] = row["region_code"]
        xs = observations.setdefault(uid, {})
        if not row["stretcher_occupancy_pct"]:
            continue
        s = row["ts_local"]
        if s not in clock:
            stamp = datetime.fromisoformat(s).replace(tzinfo=TZ)
            if stamp.minute or stamp.second:
                raise ValueError("Expected hourly records")
            clock[s] = (
                None
                if stamp.utcoffset() != stamp.replace(fold=1).utcoffset()
                else int(stamp.timestamp() // 3600)
            )
        hour = clock[s]
        if hour is None:
            continue
        value = float(row["stretcher_occupancy_pct"])
        if not math.isfinite(value) or value < 0 or hour in xs:
            raise ValueError("Invalid or duplicate measurement")
        xs[hour] = value
    return observations, region


def observation(xs: Series, hour: int) -> tuple[int, bool] | None:
    values = [xs.get(hour + n) for n in range(5)]
    if any(x is None for x in values):
        return None
    high = [float(x) > 100 for x in values if x is not None]
    first = next((h for h in range(1, 5) if high[h] and not high[h - 1]), 0)
    return first, not any(high)


def bucket(x: float) -> int:
    return int(x >= 70) + int(x >= 85) + int(x > 100) + int(x > 120)


def fit(data: dict[str, Series]) -> tuple[Counts, Counts, Counts]:
    site: Counts = defaultdict(lambda: np.zeros(5))
    shared: Counts = defaultdict(lambda: np.zeros(5))
    local: Counts = defaultdict(lambda: np.zeros(5))
    lo = int(datetime(2026, 9, 3, tzinfo=TZ).timestamp() // 3600)
    # Last target must be inside October 30.
    stop = int(datetime(2026, 10, 31, tzinfo=TZ).timestamp() // 3600) - 4
    for t in range(lo, stop):
        daypart = datetime.fromtimestamp(3600 * t, TZ).hour // 6
        for uid, xs in data.items():
            y = observation(xs, t)
            if y is None:
                continue
            k, _ = y
            site[uid][k] += 1
            for lag in range(1, 5):
                if t - lag in xs:
                    key = (lag, daypart, bucket(xs[t - lag]))
                    shared[key][k] += 1
                    local[uid, key][k] += 1
    return site, shared, local


def predict(
    data: dict[str, Series],
    regions: dict[str, str],
    issue: datetime,
    params: tuple[Counts, Counts, Counts],
) -> list[dict[str, Any]]:
    site, shared, local = params
    t = int(issue.timestamp() // 3600)
    daypart = issue.astimezone(TZ).hour // 6
    records = []
    for uid, xs in sorted(data.items()):
        lag = next((j for j in range(1, 5) if t - j in xs), None)
        if not lag or uid not in site:
            continue
        key = (lag, daypart, bucket(xs[t - lag]))
        prior = site[uid] / site[uid].sum()
        group = (shared[key] + 20 * prior) / (shared[key].sum() + 20)
        p = (local[uid, key] + 20 * group) / (local[uid, key].sum() + 20)
        records.append(
            {
                "unit": uid,
                "region": regions[uid],
                "issue": issue.isoformat(),
                "hour": t,
                "lag": lag,
                "p": p.tolist(),
                "prior": prior.tolist(),
            }
        )
    return records


def metrics(rows: list[dict[str, Any]], field: str) -> dict[str, Any]:
    y = np.asarray([r["first"] for r in rows])
    p = np.asarray([1 - r[field][0] for r in rows]) if field != "zero" else np.zeros(len(y))
    flagged = p >= 0.5
    positives = y > 0
    quiet = np.asarray([r["quiet"] for r in rows])
    hits = flagged & positives
    false = int(sum(flagged & ~positives))
    return {
        "brier": float(np.mean((p - positives) ** 2)),
        "alerts": int(sum(flagged)),
        "true_alerts": int(sum(hits)),
        "false_alerts": false,
        "missed": int(sum(~flagged & positives)),
        "precision": float(np.mean(positives[flagged])) if flagged.any() else None,
        "recall": float(hits.sum() / positives.sum()) if positives.any() else None,
        "false_alerts_per_window": false / len(rows),
        "false_alerts_in_entirely_quiet": int(sum(quiet & flagged)),
        "first_observed_lead_hours_median": float(np.median(y[hits])) if hits.any() else None,
    }


def evaluate(repo: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    log = versions(repo)
    train_sha = log["2026-10-31"][0]
    train, _ = snapshot(repo, train_sha)
    params = fit(train)
    # Seal all forecasts, including regional nominees, before loading final truth.
    issued = []
    receipts = []
    audit_file = (
        Path(__file__).resolve().parents[1] / "docs/decision_support/QC_REPLAY_PUBLICATIONS.json"
    )
    publications = json.loads(audit_file.read_text())["activities"]
    nominees = {}
    for day in range(8, 28):
        sha, commit_time = log[f"2026-11-{day:02d}"]
        issue = commit_time.replace(minute=0, second=0, microsecond=0) + HOUR
        receipt = publications[sha]
        if receipt["activity_type"] != "push" or receipt["ref"] != "refs/heads/main":
            raise ValueError("No matching public branch activity")
        pushed = datetime.fromisoformat(receipt["timestamp"])
        if not commit_time <= pushed <= issue:
            raise ValueError("Historical file was not published by issue time")
        data, regions = snapshot(repo, sha)
        rows = predict(data, regions, issue, params)
        for reg in sorted({r["region"] for r in rows}):
            candidates = [r for r in rows if r["region"] == reg]
            masses = np.array([r["p"][1:] for r in candidates])
            u, h = np.unravel_index(np.argmax(masses), masses.shape)
            nominees[issue.isoformat(), reg] = (candidates[u]["unit"], int(h) + 1)
        issued.extend(rows)
        receipts.append(
            {
                "issue": issue.isoformat(),
                "revision": sha,
                "commit": commit_time.isoformat(),
                "published_at": pushed.isoformat(),
                "public_activity_id": receipt["id"],
                "facilities": len(data),
                "forecasts": len(rows),
            }
        )
    truth, _ = snapshot(repo, FINAL)
    complete = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in issued:
        y = observation(truth.get(row["unit"], {}), row["hour"])
        row["first"], row["quiet"] = y if y is not None else (None, None)
        groups[row["issue"], row["region"]].append(row)
        if y is not None:
            complete.append(row)
    local = {
        "eligible": 0,
        "incident": 0,
        "correct_unit": 0,
        "correct_unit_hour": 0,
        "missing": 0,
        "singleton": 0,
    }
    for key, group in groups.items():
        if any(r["first"] is None for r in group):
            local["missing"] += 1
            continue
        # No location decision exists when there is only one candidate.
        if len(group) < 2:
            local["singleton"] += 1
            continue
        local["eligible"] += 1
        positive = [r for r in group if r["first"]]
        if positive:
            local["incident"] += 1
            first = min(r["first"] for r in positive)
            valid = {r["unit"] for r in positive if r["first"] == first}
            uid, predicted_hour = nominees[key]
            local["correct_unit"] += int(uid in valid)
            local["correct_unit_hour"] += int(uid in valid and predicted_hour == first)
    by_day = []
    for rec in receipts:
        dayrows = [r for r in complete if r["issue"] == rec["issue"]]
        diffs = [
            ((1 - r["p"][0]) - bool(r["first"])) ** 2
            - ((1 - r["prior"][0]) - bool(r["first"])) ** 2
            for r in dayrows
        ]
        by_day.append([sum(diffs), len(diffs)])
    totals = np.array(by_day)
    rng = np.random.default_rng(492)
    starts = rng.integers(0, len(totals) - 1, size=(5000, len(totals) // 2))
    sums = (totals[starts] + totals[starts + 1]).sum(1)
    delta = totals.sum(0)[0] / totals.sum(0)[1]
    return {
        "source": FINAL,
        "train": train_sha,
        "model": "conditional_hourly_reference",
        "full_cockpit_real_origins_scored": 0,
        "source_fields": next(
            csv.reader([git(repo, "show", f"{FINAL}:{DATA}").splitlines()[0].decode()])
        ),
        "unavailable_in_source": [
            "half_hour_internal_units",
            "nursing_staff_and_work",
            "as_of_stays",
            "dated_actions",
            "arrivals_per_half_hour",
            "issued_context_bulletins",
        ],
        "issued": len(issued),
        "scored": len(complete),
        "sites": len({r["unit"] for r in complete}),
        "candidates": sum(r["facilities"] for r in receipts),
        "incident": sum(bool(r["first"]) for r in complete),
        "quiet": sum(r["quiet"] for r in complete),
        "lag_counts": {str(i): sum(r["lag"] == i for r in complete) for i in range(1, 5)},
        "comparator": metrics(complete, "p"),
        "site_rate": metrics(complete, "prior"),
        "no_crossing": metrics(complete, "zero"),
        "region": local,
        "delta_brier": float(delta),
        "delta_interval95": np.quantile(sums[:, 0] / sums[:, 1], [0.025, 0.975]).tolist(),
        "training_labels": int(sum(v.sum() for v in params[0].values())),
        "dates": receipts,
    }, issued


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("results", type=Path)
    parser.add_argument("--predictions", type=Path)
    args = parser.parse_args()
    summary, predictions = evaluate(args.source)
    args.results.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    if args.predictions:
        args.predictions.write_text(
            "".join(json.dumps(r, allow_nan=False) + "\n" for r in predictions)
        )
