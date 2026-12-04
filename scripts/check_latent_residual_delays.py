"""Reproducible development diagnostic. No checkpoint, patient input or reserved corpus."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np

from hospitalos.latent_world.residual_delays import Array, DelayObservation, fit


def durations(rng: np.random.Generator, family: str, n: int) -> Array:
    if family == "increasing_hazard":
        return np.asarray(100 * rng.weibull(2.2, n))
    if family == "memoryless":
        return np.asarray(rng.exponential(100, n))
    if family == "two_populations":
        return np.asarray(rng.lognormal(np.log(rng.choice([35, 220], n)), 0.25))
    raise ValueError(family)


def diagnostic(family: str, seed: int = 407) -> dict[str, object]:
    train, test = [np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(2)]
    at = datetime(2026, 1, 1, tzinfo=UTC)
    history = [
        DelayObservation(
            hospital_id="development",
            operation_id=str(i),
            resource="transport",
            started_at=at,
            observed_until=at + timedelta(minutes=float(min(t, c))),
            available_at=at + timedelta(days=1),
            status="completed" if t <= c else "right_censored",
        )
        for i, (t, c) in enumerate(
            zip(durations(train, family, 1200), train.uniform(35, 245, 1200), strict=True)
        )
    ]
    law = fit(history)
    completed_only = fit([r for r in history if r.status == "completed"])
    # Independent landmarks. Score only ongoing operations, with full follow-up for scoring.
    truth = durations(test, family, 12000)
    age = test.choice([15, 45, 90, 150], len(truth))
    ongoing = truth > age
    y = truth[ongoing] - age[ongoing]
    p = np.array([0.1, 0.5, 0.9])
    scores = {}
    for method, model in [
        ("restart", law),
        ("completed_only", completed_only),
        ("conditional", law),
    ]:
        prediction = np.empty((len(y), 3))
        for a in np.unique(age):
            prediction[age[ongoing] == a] = model.remaining(
                0 if method == "restart" else float(a), p
            )
        low, median, high = prediction.T
        scores[method] = {
            "mae_minutes": round(float(np.mean(np.abs(y - median))), 2),
            "coverage80_pct": round(float(np.mean((low <= y) & (y <= high))) * 100, 2),
            "mean_width_minutes": round(float(np.mean(high - low)), 2),
        }
    return {"censored": law.right_censored, "scored": len(y), "scores": scores}


if __name__ == "__main__":
    families = ("increasing_hazard", "memoryless", "two_populations")
    print(json.dumps({f: diagnostic(f) for f in families}, indent=2))
