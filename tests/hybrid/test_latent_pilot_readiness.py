from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.latent_pilot_readiness import (
    HISTORY,
    Capture,
    ContextGrid,
    LabeledShift,
    Receipt,
    Shift,
    inspect,
    load_lines,
    main,
)
from scripts.replay_latent_shifts import forecast


def example(day: int = 1) -> tuple[Shift, Capture, LabeledShift]:
    base = datetime(2026, 6, day, 8, tzinfo=UTC)
    shift = Shift(
        hospital_id="DEMO",
        shift_id=f"shift-{day}",
        source="planning-demo",
        registered_at=base - timedelta(days=7),
        start=base,
        end=base + timedelta(hours=8),
        donor="A",
        receiver="B",
        loan_start_at=base + timedelta(hours=1),
        loan_fte=0.5,
        loan_minutes=120.0,
    )
    receipts = []
    for unit in ("A", "B"):

        def add(
            signal: str, value: Any, observed: datetime, slot: int = 0, unit: str = unit
        ) -> None:
            receipts.append(
                Receipt(
                    unit=unit,
                    signal=signal,
                    slot=slot,
                    observed_at=observed,
                    available_at=min(base, observed + timedelta(minutes=5)),
                    source="synthetic-source",
                    value=value,
                )
            )

        for slot in range(-5, 1):
            ts = base + timedelta(minutes=30 * slot)
            for signal, number in zip(HISTORY, (1, 0, 2.0, 0, 0.0), strict=True):
                add(signal, number, ts, slot)
        # A known empty census or allocation ledger is an explicit source record.
        for signal in ("stays", "commitments"):
            add(signal, [], base)
        flat_grid = {
            "starts_at": base.isoformat(),
            "step_minutes": 30,
            "semantics": "piecewise_constant",
            "values": [0.0] * 9,
        }
        settings = {
            "beds": 10,
            "nurses": 3.0,
            "arrivals_per_hour": 1.0,
            "thresholds": {
                "minimum_nurses": 2.0,
                "occupied_fraction": 0.90,
                "queue_patients": 4,
                "outstanding_nursing_minutes": 30.0,
            },
            "outgoing_edges": [{"source": "A", "target": "B", "weight": 1.0}]
            if unit == "A"
            else [],
            "programmed_activity": flat_grid,
            "gathering_activity": flat_grid,
            "weather_anomaly": flat_grid,
        }
        for signal, value in settings.items():
            add(signal, value, base - timedelta(minutes=30))
    c = Capture(
        hospital_id=shift.hospital_id,
        shift_id=shift.shift_id,
        decision_at=base,
        observed_at=base,
        receipts=tuple(receipts),
    )
    frames = []
    for i in range(1, 9):
        event = base + timedelta(minutes=30 * i)
        frames.append(
            {
                "at": event,
                "available_at": event + timedelta(minutes=6),
                "wards": {
                    u: {"waiting": 0, "occupied": 0, "nursing_backlog_minutes": 0.0}
                    for u in ("A", "B")
                },
            }
        )
    truth = LabeledShift.model_validate(
        {
            "shift_id": shift.shift_id,
            "truth": {
                "hospital_id": shift.hospital_id,
                "origin_at": base,
                "new_action_during_followup": False,
                "frames": frames,
            },
        }
    )
    return shift, c, truth


def test_denominator_and_roundtrip_to_frozen_forecast() -> None:
    s, c, y = example()
    no_capture, _, _ = example(2)
    s3, c3, _ = example(3)
    c3 = c3.model_copy(
        update={
            "receipts": tuple(
                r for r in c3.receipts if not (r.unit == "B" and r.signal == "commitments")
            )
        }
    )
    report, requests = inspect([s, no_capture, s3], [c, c3], [y], "synthetic")
    assert report["scheduled"] == 3 and report["valid_inputs"] == 1 and report["coverage"] == 1 / 3
    assert report["input_exclusions"] == {"no_capture": 1, "signal_incomplete": 1}
    assert report["signals"]["commitments"]["status"] == {
        "available": 3,
        "no_capture": 2,
        "missing": 1,
    }
    assert report["signals"]["waiting"]["expected"] == 36
    assert report["signals"]["waiting"]["source_latency_min_p50_p95"] == [5.0, 5.0]
    assert report["admissible_declared_loans"] == report["replayable_with_observed_followup"] == 1
    assert report["followup_for_valid_inputs"]["receiver_queue_below_in_all_observations"] == 1
    assert requests[0].plans[0].moves[0].source == "A"
    assert requests[0].plans[0].moves[0].start_min == 60
    assert len(forecast([requests[0].model_dump(mode="json")])) == 1


def test_temporal_revisions_source_unknown_and_loan_feasibility() -> None:
    s, c, _ = example()
    row = next(r for r in c.receipts if r.signal == "nurses" and r.unit == "A")
    late = row.model_copy(
        update={"available_at": c.decision_at + timedelta(minutes=2), "revision": 2, "value": 1.0}
    )
    # An unavailable correction cannot remove the earlier fact or change the median latency.
    newer = c.model_copy(update={"receipts": (*c.receipts, row, late)})
    report, requests = inspect([s], [newer], [], "synthetic")
    assert report["admissible_declared_loans"] == 1 and requests[0].origin.wards[0].nurses == 3
    remove = tuple(r for r in c.receipts if r != row)
    for change, status in (
        ({"available_at": None}, "missing_availability_time"),
        ({"source": None}, "missing_source"),
        ({"observed_at": None}, "missing_measurement_time"),
        ({"value": None}, "unknown"),
        ({"available_at": late.available_at}, "late"),
    ):
        altered = row.model_copy(update=change)
        report, requests = inspect(
            [s], [c.model_copy(update={"receipts": (*remove, altered)})], [], "synthetic"
        )
        assert report["signals"]["nurses"]["status"][status] == 1 and not requests
    for delta, next_status in (
        ({"value": 55.0}, "conflict"),
        ({"source": "unmapped-source"}, "conflict"),
    ):
        altered = row.model_copy(update=delta)
        report, _ = inspect(
            [s], [c.model_copy(update={"receipts": (*c.receipts, altered)})], [], "synthetic"
        )
        assert report["signals"]["nurses"]["status"][next_status] == 1
    limited = row.model_copy(update={"value": 2.0})
    report, _ = inspect(
        [s], [c.model_copy(update={"receipts": (*remove, limited)})], [], "synthetic"
    )
    assert report["valid_inputs"] == 1 and report["admissible_declared_loans"] == 0
    with pytest.raises(ValueError, match="Duplicate keys"):
        inspect([s, s], [c], [], "synthetic")
    assert inspect([], [], [], "hospital")[0]["coverage"] is None


def test_malformed_capture_stays_in_denominator_and_delayed_origin_requires_factual_initial_state(
    tmp_path: Path,
) -> None:
    s, c, y = example()
    invalid_capture = tmp_path / "records.jsonl"
    broken = c.model_dump(mode="json")
    broken["receipts"][0]["revision"] = "bad"
    invalid_capture.write_text(json.dumps(broken) + "\n")
    invalid: set[tuple[str, str]] = set()
    rows = load_lines(invalid_capture, Capture, invalid)
    report, _ = inspect([s], rows, [], "hospital", frozenset(invalid))
    assert report["input_exclusions"] == {"invalid_capture": 1}
    assert report["scheduled"] == report["received_captures"] == 1
    later = c.model_copy(update={"decision_at": c.decision_at + timedelta(minutes=7)})
    raw_y = y.model_dump()
    raw_y["truth"]["origin_at"] = later.decision_at
    for f in raw_y["truth"]["frames"]:
        f["at"] += timedelta(minutes=7)
        f["available_at"] += timedelta(minutes=7)
    follow = LabeledShift.model_validate(raw_y)
    report, _ = inspect([s], [later], [follow], "synthetic")
    assert report["valid_inputs"] == 1 and report["replayable_with_observed_followup"] == 0
    assert report["followup_for_valid_inputs"]["missing_decision_state_for_onset"] == 1


def test_future_covariate_grid_preserves_physical_windows() -> None:
    s, c, _ = example()
    grid = ContextGrid(
        starts_at=c.decision_at - timedelta(hours=1),
        step_minutes=30,
        semantics="piecewise_constant",
        values=(3.0, 3.0, 3.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    )
    # Only 23 minutes of the first decision-aligned slot still carry the anomaly.
    issue = c.decision_at + timedelta(minutes=7)
    assert grid.half_hours(issue) == pytest.approx([2.3, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    with pytest.raises(ValueError, match="cover"):
        grid.half_hours(issue + timedelta(hours=4))
    uid = s.receiver
    updated = tuple(
        r.model_copy(update={"value": grid.model_dump(mode="json")})
        if r.signal == "weather_anomaly" and r.unit == uid
        else r
        for r in c.receipts
    )
    result, requests = inspect(
        [s], [c.model_copy(update={"decision_at": issue, "receipts": updated})], [], "synthetic"
    )
    assert result["valid_inputs"] == 1
    assert requests[0].context[uid].weather_anomaly == pytest.approx(grid.half_hours(issue))


def test_pilot_loan_uses_physical_start_and_does_not_shift_a_missed_slot() -> None:
    s, c, _ = example()
    revised = c.model_copy(update={"decision_at": c.decision_at + timedelta(minutes=7)})
    _, requests = inspect([s], [revised], [], "synthetic")
    assert requests[0].plans[0].moves[0].start_min == 53.0
    assert requests[0].plans[0].reference_at == requests[0].origin.at
    missed = s.model_copy(update={"loan_start_at": s.start})
    report, requests = inspect([missed], [revised], [], "synthetic")
    assert report["valid_inputs"] == 1 and not requests[0].plans
    assert report["loan_exclusions_at_decision"] == {"start_already_passed": 1}


def test_h4_pilot_does_not_count_an_h8_followup_as_matched() -> None:
    shift, capture, label = example()
    frames = label.truth.frames
    tail = tuple(
        f.model_copy(
            update={
                "at": f.at + timedelta(hours=4),
                "available_at": f.available_at + timedelta(hours=4),
            }
        )
        for f in frames
    )
    full = label.model_copy(
        update={"truth": label.truth.model_copy(update={"frames": frames + tail})}
    )
    result, _ = inspect([shift], [capture], [full], "synthetic")
    assert result["followup_for_valid_inputs"]["mismatch"] == 1
    assert result["replayable_with_observed_followup"] == 0

    audit: list[dict[str, Any]] = []
    extra, _, _ = example(2)
    report, requests = inspect([extra, shift], [capture], [full], "synthetic", concordance=audit)
    assert len(requests) == 1 and report["coverage"] == 0.5
    assert report["replayable_with_observed_followup"] == 0
    assert report["h4_observation_concordance"] == {
        "valid_input_shifts": 1,
        "with_h4_observations": 1,
        "by_status": {"h8_prefix_only": 1},
    }
    assert len(audit) == 1 and audit[0]["frames"] == label.truth.model_dump(mode="json")["frames"]
    for pair in ([label, full], [full, label]):
        audit = []
        report, _ = inspect([shift], [capture], pair, "synthetic", concordance=audit)
        assert report["replayable_with_observed_followup"] == 1
        assert report["h4_observation_concordance"]["by_status"] == {"native_h4": 1}
        assert len(audit) == 1 and audit[0]["selected_source_hours"] == 4
    # A keyed malformed sibling cannot be rescued by a valid label in the same batch.
    report, _ = inspect(
        [shift],
        [capture],
        [label],
        "synthetic",
        invalid_follows=frozenset({(shift.hospital_id, shift.shift_id)}),
        concordance=[],
    )
    assert report["h4_observation_concordance"]["by_status"] == {"invalid": 1}
    assert report["replayable_with_observed_followup"] == 0
    with pytest.raises(ValueError, match="independent schedule"):
        inspect([extra], [], [full], "synthetic", concordance=[])


def test_concordance_cli_on_shipped_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = (
        Path(__file__).resolve().parents[2] / "docs/decision_support/LATENT_PILOT_READINESS_EXAMPLE"
    )
    output = tmp_path / "concordance.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "readiness",
            "pilot",
            str(data / "calendrier.jsonl"),
            str(data / "captures.jsonl"),
            "--followup",
            str(data / "suivis.jsonl"),
            "--provenance",
            "synthetic",
            "--concordance-h4",
            str(output),
        ],
    )
    main()
    report = json.loads(capsys.readouterr().out)
    assert (report["scheduled"], report["valid_inputs"], report["coverage"]) == (3, 1, 1 / 3)
    assert report["h4_observation_concordance"]["by_status"] == {"native_h4": 1}
    saved = output.read_text()
    record = json.loads(saved)
    assert record["shift_id"] == "shift-1" and record["status"] == "native_h4"
    assert len(record["frames"]) == 8
    with pytest.raises(FileExistsError):
        main()
    assert output.read_text() == saved
