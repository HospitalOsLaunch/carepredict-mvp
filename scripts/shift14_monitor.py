"""As-of admission drift and observation quality for offline comparisons.

Each interval supplies two log likelihood ratios at unit correction strength
against the physical baseline. Scan recent contiguous suffixes for a change
in either direction from this site's historical log advantage per opportunity.
Scaling helps sites with different exposures share a threshold. No normality
or independence of the overlapping windows is assumed.

Calibration ranks the complete three-look maximum once per stable site.
The nominal 10% bound concerns *drift* on exchangeable sites at those looks.
It excludes freshness and support holds. A tail rank is neither a posterior
probability of change nor a guarantee of a plan's safety or forecast accuracy.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from hospitalos.latent_world.regime import SCALES, Evidence, Model, stamp, utc
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.intrashift_stream import STEP, Stream

Row = dict[str, Any]
VERSION = "admission-change-v1"
TICKS = (4, 9, 15)
SITES = 24
RANK = (9 * (SITES + 1) + 9) // 10
UNIT = SCALES.index(1.0)
EXPERTS: tuple[Model, ...] = ("linear", "graph")
LOOKBACK = timedelta(days=7)
GUARD = timedelta(hours=8)
WINDOW = 8
MIN_HISTORY = 16
MIN_TRIALS = 2
VAR_FLOOR = 0.01
MAX_AGE_MINUTES = 90


def _scan(rows: list[Evidence], at: datetime) -> Row:
    """Rows must be ordered and already restricted to information available at issue."""
    prior: list[Evidence] = []
    recent: list[Evidence] = []
    end = None
    for e in rows:
        if (
            e.end - e.start != STEP
            or e.recorded > at
            or (e.site, e.bundle) != (rows[0].site, rows[0].bundle)
            or (end is not None and e.start < end)
        ):
            raise ValueError("Expected one as-of half-hour stream in event order")
        if at - LOOKBACK <= e.start and e.end <= at - GUARD:
            prior.append(e)
        elif e.start >= at - GUARD:
            if end != e.start:
                recent.clear()
            recent.append(e)
        end = e.end
    recent = recent[-WINDOW:]
    history_trials = sum(e.trials for e in prior)
    recent_trials = sum(e.trials for e in recent)
    report: Row = {
        "latest_end": stamp(end) if end is not None else None,
        "age_minutes": (at - end).total_seconds() / 60 if end is not None else None,
        "history_intervals": len(prior),
        "history_trials": history_trials,
        "recent_intervals": len(recent),
        "recent_trials": recent_trials,
        "score": None,
        "expert": None,
        "window": None,
        "direction": None,
        "window_trials": None,
        "baseline_per_trial": None,
        "recent_per_trial": None,
    }
    if (
        len(prior) < MIN_HISTORY
        or history_trials < MIN_HISTORY
        or len(recent) < 2
        or recent_trials < MIN_TRIALS
    ):
        return report

    best = -1.0
    for model in EXPERTS:
        mu = math.fsum(e.scores(model)[UNIT] for e in prior) / history_trials
        # Empirical variance per trial with a fixed floor for nearly flat experts.
        variance = max(
            VAR_FLOOR,
            math.fsum((e.scores(model)[UNIT] - mu * e.trials) ** 2 for e in prior) / history_trials,
        )
        total = 0.0
        n = 0
        for width, e in enumerate(reversed(recent), 1):
            n += e.trials
            total += e.scores(model)[UNIT]
            if width < 2 or n < MIN_TRIALS:
                continue
            change = total - mu * n
            score = abs(change) / math.sqrt(variance * n * (1 + n / history_trials))
            if not math.isfinite(score):
                raise ValueError("Nonfinite admission change")
            if score > best:
                best = score
                report.update(
                    score=score,
                    expert=model,
                    window=width,
                    window_trials=n,
                    direction="higher" if change > 0 else "lower" if change < 0 else "unchanged",
                    baseline_per_trial=mu,
                    recent_per_trial=total / n,
                )
    return report


def signals(stream: Stream, req: ScenarioRequest) -> Row:
    """Observe only received, validated prefixes for the requested site and model.

    Pending counts include unresolved rows of older shifts for diagnosis only.
    An old gap cannot hold a later healthy shift. Freshness is based on the last
    usable event end, so receiving an ancient backlog cannot reset the clock.
    """
    site, at = req.origin.hospital_id, utc(req.origin.at)
    if at < stream.models.bundle.available_at:
        raise ValueError("Model unavailable at decision")
    version = stream.db.execute("PRAGMA data_version").fetchone()
    rows = stream.intervals(site, at)
    pending = stream.as_of(site, at, "linear").pending
    if version != stream.db.execute("PRAGMA data_version").fetchone():
        raise ValueError("Concurrent observation update. Refresh this decision")
    return {
        "version": VERSION,
        "site": site,
        "at": stamp(at),
        "bundle": stream.models.key,
        "pending": pending,
        **_scan(rows, at),
    }


def _number(x: Any) -> float:
    if type(x) not in (int, float) or not math.isfinite(x) or x < 0:
        raise ValueError("Expected a finite nonnegative monitor statistic")
    return float(x)


def _validate(s: Row) -> datetime:
    if (
        s["version"] != VERSION
        or not s["site"]
        or not s["bundle"]
        or any(
            type(s[k]) is not int or s[k] < 0
            for k in (
                "pending",
                "history_trials",
                "history_intervals",
                "recent_trials",
                "recent_intervals",
            )
        )
    ):
        raise ValueError("Invalid monitor evidence")
    at = utc(datetime.fromisoformat(s["at"]))
    if s["latest_end"] is None:
        if s["age_minutes"] is not None or s["history_intervals"] or s["recent_intervals"]:
            raise ValueError("Missing evidence timestamp")
    else:
        end = utc(datetime.fromisoformat(s["latest_end"]))
        if _number(s["age_minutes"]) != (at - end).total_seconds() / 60:
            raise ValueError("Incorrect evidence age")
    supported = (
        s["history_intervals"] >= MIN_HISTORY
        and s["history_trials"] >= MIN_HISTORY
        and s["recent_intervals"] >= 2
        and s["recent_trials"] >= MIN_TRIALS
    )
    if supported != (s["score"] is not None):
        raise ValueError("Change score inconsistent with exposure")
    if supported:
        _number(s["score"])
    return at


def fit(rows: list[tuple[int, int, Row]]) -> Row:
    """Fix a single threshold across experts, suffixes and repeated looks."""
    sites: dict[int, dict[int, Row]] = {}
    bundles = set()
    times = []
    for site, tick, s in rows:
        at = _validate(s)
        group = sites.setdefault(site, {})
        if (
            type(site) is not int
            or s["site"] != f"S{site}"
            or type(tick) is not int
            or tick not in TICKS
            or tick in group
        ):
            raise ValueError("Unexpected or duplicated calibration decision")
        times.append(at)
        bundles.add(s["bundle"])
        group[tick] = s
    if len(sites) != SITES or len(bundles) != 1:
        raise ValueError("Require 24 distinct calibration sites with a common bundle")
    maxima = []
    for group in sites.values():
        if (
            set(group) != set(TICKS)
            or len({_validate(s) - tick * STEP for tick, s in group.items()}) != 1
        ):
            raise ValueError("Missing or mistimed calibration decision")
        # Unsupported observations cannot trigger drift. Retain even sites
        # with no usable scan rather than conditioning on calibration quality.
        maxima.append(max(float(s["score"] or 0.0) for s in group.values()))
    if not any(s["score"] is not None for _, _, s in rows):
        raise ValueError("No supported calibration scans")
    maxima.sort()
    return {
        "version": VERSION,
        "bundle": next(iter(bundles)),
        "last_signal_at": stamp(max(times)),
        "sites": sorted(sites),
        "ticks": list(TICKS),
        "rank": RANK,
        "maxima": maxima,
        "threshold": maxima[RANK - 1],
        "max_age_minutes": MAX_AGE_MINUTES,
    }


def assess(cal: Row, signals: Row) -> Row:
    """A hold removes support for calibrated claims, never authorizes action."""
    s = signals
    at = _validate(s)
    maxima = [_number(v) for v in cal["maxima"]]
    if (
        cal["version"] != VERSION
        or cal["bundle"] != s["bundle"]
        or at <= utc(datetime.fromisoformat(cal["last_signal_at"]))
        or len(set(cal["sites"])) != SITES
        or len(cal["sites"]) != SITES
        or s["site"] in {f"S{v}" for v in cal["sites"]}
        or cal["ticks"] != list(TICKS)
        or cal["rank"] != RANK
        or len(maxima) != SITES
        or maxima != sorted(maxima)
        or _number(cal["threshold"]) != maxima[RANK - 1]
        or cal["max_age_minutes"] != MAX_AGE_MINUTES
    ):
        raise ValueError("Incompatible, unavailable or overlapping monitor calibration")
    score = s["score"]
    p = (1 + sum(v >= score for v in maxima)) / (SITES + 1) if score is not None else None
    drift = score is not None and score > cal["threshold"]
    stale = s["age_minutes"] is None or s["age_minutes"] > MAX_AGE_MINUTES
    reasons = []
    if s["latest_end"] is None:
        reasons.append("cold_start")
    elif stale:
        reasons.append("stale_evidence")
    if s["history_intervals"] < MIN_HISTORY or s["history_trials"] < MIN_HISTORY:
        reasons.append("insufficient_history")
    if s["recent_intervals"] < 2 or s["recent_trials"] < MIN_TRIALS:
        reasons.append("insufficient_recent")
    if drift:
        reasons.append("admission_drift")
    return {
        **s,
        "threshold": cal["threshold"],
        "p_value": p,
        "drift": drift,
        "stale": stale,
        "insufficient": score is None,
        "withhold": bool(reasons),
        "reasons": reasons,
    }
