"""Read-only IDE staffing calibration, downstream of automatic plan selection."""

from __future__ import annotations

from bisect import bisect_left
from datetime import timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from .contracts import PublicSnapshot, Recommendation
from .resources import roster_known
from .snapshot import CONFIG_DIR, load_json, sha


@lru_cache(maxsize=1)
def calibration() -> dict[str, Any]:
    return load_json(CONFIG_DIR / "STAFFING_TENSION_H4.json")


def interpolate(curve: dict[str, list[float]], x: float) -> float:
    """Piecewise-linear isotonic prediction with clipped endpoints, as in training."""
    knots, values = curve["x"], curve["y"]
    i = bisect_left(knots, x)
    if i == 0:
        return values[0]
    if i == len(knots):
        return values[-1]
    fraction = (x - knots[i - 1]) / (knots[i] - knots[i - 1])
    return values[i - 1] + fraction * (values[i] - values[i - 1])


def staffing_observation(
    unit: str, snapshot: PublicSnapshot, reco: Recommendation
) -> dict[str, Any]:
    model = calibration()
    start = snapshot.as_of + timedelta(hours=model["lead_hours"])
    hours = model["duration_hours"]
    zone = ZoneInfo(snapshot.unit.timezone)
    bundle = reco.bundle
    baseline = (
        next(
            (e for e in bundle.evaluations if e.plan.plan_id == reco.baseline_plan_id),
            None,
        )
        if bundle
        else None
    )
    rows: list[dict[str, Any]] = []
    skill = model["skill"]
    if (
        reco.mode == "auto"
        and not snapshot.issues
        and reco.snapshot_fingerprint == snapshot.fingerprint
        and baseline
        and baseline.plan.is_baseline
        and baseline.admissible
        and all(roster_known(snapshot, skill, start, hours))
    ):
        by_time = {p.start_utc: p for p in baseline.trajectory}
        for offset in range(hours):
            at = start + timedelta(hours=offset)
            p = by_time.get(at)
            if p is None or skill not in p.demand_minutes or skill not in p.staff_scheduled:
                rows.clear()
                break
            margin = (
                round(p.demand_minutes[skill])
                - model["nominal_minutes_per_hour"] * p.staff_scheduled[skill]
            )
            rows.append(
                {
                    "start": at.isoformat(),
                    "signed_deficit_minutes": margin,
                    "probability": interpolate(model["risk"], margin),
                    "expected_uncovered_minutes": interpolate(model["severity"], margin),
                }
            )
    body = {
        "model_version": model["version"],
        "unit": unit,
        "unit_id": snapshot.unit.unit_id,
        "snapshot_id": snapshot.snapshot_id,
        "as_of": snapshot.as_of.isoformat(),
        "recommendation_id": reco.recommendation_id,
        "baseline_plan_id": reco.baseline_plan_id,
        "threshold_minutes": model["target_minutes"],
        "synthetic": snapshot.synthetic,
        "studied_shift": start.astimezone(zone).hour == model["training_local_window"][0],
        "hours": rows,
    }
    return {"observation_id": "ide-h4-" + sha(body)[:24], **body}
