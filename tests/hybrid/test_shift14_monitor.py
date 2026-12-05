"""The monitor detects changes in *observed* admission evidence only."""

from __future__ import annotations

import json
import math
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import torch

from hospitalos.latent_world.admission_residual import Residual
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.regime import SCALES, Evidence, stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import heads
from scripts.intrashift_stream import STEP, Observation, Stream
from scripts.latent_regime import Models
from scripts.latent_regime_data import draw, request
from scripts.latent_residual_fit import Bundle
from scripts.shift14_monitor import TICKS, VERSION, Row, _scan, assess, fit, signals

AT = datetime(2026, 11, 1, 12, tzinfo=UTC)


def event(end: datetime, *, graph: float = 1.0, linear: float = 1.0, n: int = 1) -> Evidence:
    return Evidence(
        "S100",
        "B",
        end - STEP,
        end,
        end,
        end,
        "example",
        n,
        tuple(n * k * graph for k in SCALES),
        tuple(n * k * linear for k in SCALES),
    )


def prior(at: datetime = AT) -> list[Evidence]:
    return [event(at - i * STEP) for i in reversed(range(32, 48))]


def signal(rows: list[Evidence], at: datetime = AT) -> Row:
    return {
        "site": "S100",
        "bundle": "B",
        "version": VERSION,
        "at": stamp(at),
        "pending": 0,
        **_scan(rows, at),
    }


def calibration() -> list[tuple[int, int, Row]]:
    rows = []
    for site in range(24):
        for t in TICKS:
            at = AT - timedelta(days=2) + t * STEP
            s = signal([*prior(at), event(at - STEP), event(at)], at)
            s.update(site=f"S{site}", score=float(site + 1 if t == 9 else 0))
            rows.append((site, t, s))
    return rows


def test_maximum_per_site_not_per_look_strict_tail_and_ties() -> None:
    rows = calibration()
    cal = fit(rows)
    assert fit(rows[::-1]) == json.loads(json.dumps(cal))
    assert cal["rank"] == 23 and cal["threshold"] == 23.0
    s = signal([*prior(), event(AT - STEP), event(AT)])
    tied = assess(cal, {**s, "score": 23.0})
    assert tied["p_value"] == 3 / 25 and not tied["withhold"]
    over = assess(cal, {**s, "score": math.nextafter(23.0, 24.0)})
    assert over["p_value"] == 2 / 25 and over["reasons"] == ["admission_drift"]
    # A site with no support has zero chance of a drift alarm. It stays in the panel.
    missing = [
        (i, t, {**signal([], datetime.fromisoformat(v["at"])), "site": "S23"} if i == 23 else v)
        for i, t, v in rows
    ]
    recal = fit(missing)
    assert recal["maxima"][0] == 0.0 and recal["threshold"] == 22.0


@pytest.mark.parametrize(
    "expert,direction,v", [("linear", "lower", -2.0), ("graph", "higher", 4.0)]
)
def test_known_change_scan_normalizes_by_opportunities_and_recovers(
    expert: str, direction: str, v: float
) -> None:
    cal = fit(calibration())
    x = [*prior(), event(AT - 3 * STEP, n=12), event(AT - 2 * STEP)]
    x.extend(
        event(
            AT - i * STEP,
            n=2,
            graph=v if expert == "graph" else 1.0,
            linear=v if expert == "linear" else 1.0,
        )
        for i in [1, 0]
    )
    r = assess(cal, signal(x))
    assert r["score"] == pytest.approx(12 / math.sqrt(0.01 * 4 * (1 + 4 / 16)))
    assert r["expert"] == expert and r["direction"] == direction
    assert r["window"] == 2 and r["window_trials"] == 4
    assert r["drift"] and r["withhold"] and not r["stale"]
    x.extend(event(AT + i * STEP, n=3) for i in range(1, 9))
    recovered = assess(cal, signal(x, AT + 8 * STEP))
    assert recovered["score"] == 0.0 and not recovered["withhold"]


def test_limited_support_and_age_are_separate_from_a_detected_change() -> None:
    cal = fit(calibration())
    assert assess(cal, signal([]))["reasons"] == [
        "cold_start",
        "insufficient_history",
        "insufficient_recent",
    ]
    rows = [*prior(), event(AT - 4 * STEP), event(AT - 3 * STEP)]
    exact = assess(cal, signal(rows))
    assert exact["age_minutes"] == 90 and not exact["withhold"]
    stale = assess(cal, signal(rows, AT + timedelta(microseconds=1)))
    assert stale["stale"] and not stale["drift"] and not stale["insufficient"]
    assert stale["reasons"] == ["stale_evidence"]
    short = assess(cal, signal(rows[1:]))
    assert short["insufficient"] and short["score"] is None and short["p_value"] is None
    assert short["reasons"] == ["insufficient_history"]
    # A gap cannot join separated bursts into one two-cell scan.
    for x in ([*rows, event(AT)], [*prior(), event(AT - STEP, n=0), event(AT)]):
        y = assess(cal, signal(x))
        assert y["reasons"] == ["insufficient_recent"] and not y["drift"]


def test_reject_mixed_or_future_evidence_and_invalid_calibration() -> None:
    e = event(AT)
    for mixed in ([*prior(), replace(e, site="other")], [e, e], [replace(e, recorded=AT + STEP)]):
        with pytest.raises(ValueError):
            signal(mixed)
    rows = calibration()
    for bad in (rows[:-1], rows + rows[:1], [(0, 9, rows[0][2]), *rows[1:]]):
        with pytest.raises(ValueError):
            fit(bad)
    cal = fit(rows)
    s = signal([*prior(), event(AT - STEP), event(AT)])
    for change in (
        {"bundle": "different"},
        {"site": "S12"},
        {"score": float("nan")},
        {"age_minutes": -1},
    ):
        with pytest.raises(ValueError):
            assess(cal, {**s, **change})
    with pytest.raises(ValueError):
        assess({**cal, "last_signal_at": s["at"]}, s)
    with pytest.raises(ValueError):
        assess({**cal, "threshold": 0.0}, s)


def observations(q: ScenarioRequest, day: int) -> list[Observation]:
    y = draw(q, 11100, day, 0)[1, 0]
    return [
        (i, row, q.origin.at + (i + 1) * STEP, q.origin.at + (i + 1) * STEP)
        for i, row in enumerate(y)
    ]


def test_monitor_on_reopened_journal_replays_old_gaps_without_looking_ahead(tmp_path: Path) -> None:
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(121)
        nets = {"graph-510": Residual("graph"), "linear": Residual("linear")}
        models = Models(Bundle(GraphWorld(), heads(), nets, AT - timedelta(days=30)), "B")
    baseline, current = request(11100, 0), request(11100, 1)
    x = observations(current, 1)
    cutoff = current.origin.at + 8 * STEP

    def decision(at: datetime) -> ScenarioRequest:
        return current.model_copy(update={"origin": current.origin.model_copy(update={"at": at})})

    cal = fit(calibration())
    path = tmp_path / "observed.db"
    with closing(Stream(path, models)) as stream:
        stream.append_many(baseline, "no_op", observations(baseline, 0))
        stream.append_many(current, "no_op", [x[0], *x[2:]])
        before = signals(stream, decision(cutoff))
        assert before["pending"] == 6 and before["recent_intervals"] == 1
        assert assess(cal, before)["stale"]
        i, row, release, _ = x[1]
        stream.append(current, "no_op", i, row, release, cutoff + STEP)
    with closing(Stream(path, models)) as stream:
        assert signals(stream, decision(cutoff)) == before
        recovered = signals(stream, decision(cutoff + STEP))
        assert recovered["pending"] == 0 and recovered["age_minutes"] == 0
        assert recovered["recent_intervals"] == 8 and recovered["history_intervals"] == 16
        assert not assess(cal, recovered)["insufficient"]
        other = decision(cutoff).model_copy(
            update={"origin": decision(cutoff).origin.model_copy(update={"hospital_id": "unseen"})}
        )
        assert signals(stream, other)["latest_end"] is None
    with closing(Stream(path, replace(models, key="other"))) as stream:
        assert signals(stream, decision(cutoff))["latest_end"] is None
