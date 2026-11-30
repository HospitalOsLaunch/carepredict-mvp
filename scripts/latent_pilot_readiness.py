"""In-situ shift coverage and receipt delays for the two-unit nursing-loan pilot."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TypeVar

import numpy as np
from pydantic import Field, field_validator, model_validator

from hospitalos.latent_world.contract import Control, Move
from hospitalos.latent_world.observations import Truth
from hospitalos.latent_world.scenario_contract import Candidate, Index, ScenarioRequest
from hospitalos.operational.contract import Closed, Identifier, instant
from scripts.latent_h4_concordance import H4Match, audit_row, match_h4

HISTORY = ("waiting", "occupied", "nursing_backlog_minutes", "arrivals", "staffing_delta")
CONFIG = ("beds", "nurses", "arrivals_per_hour", "thresholds", "outgoing_edges")
CONTEXT = ("programmed_activity", "weather_anomaly", "gathering_activity")
SIGNALS = (*HISTORY, *CONFIG, *CONTEXT, "stays", "commitments")


Row = TypeVar("Row", bound=Closed)


class Shift(Closed):
    hospital_id: Identifier
    shift_id: Identifier
    source: Identifier
    registered_at: datetime
    start: datetime
    end: datetime
    donor: Identifier
    receiver: Identifier
    loan_start_at: datetime
    loan_fte: Control
    loan_minutes: Annotated[float, Field(gt=0, le=240, allow_inf_nan=False)]

    @field_validator("start", "end", "registered_at", "loan_start_at")
    @classmethod
    def dated(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if self.registered_at > self.start or self.start >= self.end or self.donor == self.receiver:
            raise ValueError("Invalid shift interval or donor/receiver pair")
        return self


class Receipt(Closed):
    unit: Identifier
    signal: str
    slot: Annotated[int, Field(strict=True, ge=-5, le=0)] = 0
    observed_at: datetime | None
    available_at: datetime | None
    source: Identifier | None
    revision: Annotated[int, Field(ge=1, strict=True)] = 1
    value: Any

    @field_validator("observed_at", "available_at")
    @classmethod
    def dated(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.observed_at and self.available_at and self.observed_at > self.available_at:
            raise ValueError("Source availability cannot precede its measurement")
        if self.signal not in SIGNALS or (self.signal not in HISTORY and self.slot != 0):
            raise ValueError("Unknown signal or invalid history slot")
        return self

    def availability(self) -> datetime:
        assert self.available_at is not None
        return self.available_at


class Capture(Closed):
    hospital_id: Identifier
    shift_id: Identifier
    decision_at: datetime
    observed_at: datetime
    receipts: tuple[Receipt, ...]

    @field_validator("decision_at", "observed_at")
    @classmethod
    def dated(cls, value: datetime) -> datetime:
        return instant(value)


class ContextGrid(Closed):
    """Issued piecewise-constant external index with explicit physical coverage."""

    starts_at: datetime
    step_minutes: Annotated[int, Field(strict=True, ge=1)]
    values: Annotated[tuple[Index, ...], Field(min_length=1)]
    semantics: Literal["piecewise_constant"]

    @field_validator("starts_at")
    @classmethod
    def dated(cls, value: datetime) -> datetime:
        return instant(value)

    def half_hours(self, decision: datetime) -> list[float]:
        offset = (decision - self.starts_at).total_seconds() / 60
        if offset < 0 or offset + 240 > self.step_minutes * len(self.values):
            raise ValueError("Bulletin does not cover the full prospective window")
        edges = np.arange(len(self.values) + 1) * self.step_minutes
        result = []
        for h in range(8):
            lo = offset + h * 30
            overlaps = np.maximum(0.0, np.minimum(edges[1:], lo + 30) - np.maximum(edges[:-1], lo))
            result.append(float(np.clip(np.dot(overlaps, self.values) / 30, -3, 3)))
        return result


class LabeledShift(Closed):
    shift_id: Identifier
    truth: Truth


def load_lines(
    path: Path, schema: type[Row], rejected: set[tuple[str, str]] | None = None
) -> list[Row]:
    result = []
    with path.open(encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            if line.strip():
                try:
                    result.append(schema.model_validate_json(line))
                except ValueError:
                    if rejected is not None:
                        # Quarantine a keyed malformed row without silently dropping its shift.
                        try:
                            raw = json.loads(line)
                            site = (
                                raw["truth"]["hospital_id"]
                                if schema is LabeledShift
                                else raw["hospital_id"]
                            )
                            key = site, raw["shift_id"]
                            if all(isinstance(x, str) and x for x in key) and key not in rejected:
                                rejected.add(key)
                                continue
                        except (ValueError, KeyError, TypeError):
                            pass
                    raise ValueError(
                        f"Invalid {schema.__name__} at line {i} (details kept local)"
                    ) from None
    return result


def choose(rows: list[Receipt], cutoff: datetime, snapshot: datetime) -> tuple[str, Receipt | None]:
    if not rows:
        return "missing", None
    timed = [r for r in rows if r.available_at is not None]
    if not timed:
        return "missing_availability_time", None
    seen = [r for r in timed if r.availability() <= cutoff]
    if not seen:
        return "late", min(timed, key=lambda r: r.availability())
    last = max(r.revision for r in seen)
    latest = [r for r in seen if r.revision == last]
    values = {
        (r.source, r.observed_at, json.dumps(r.value, sort_keys=True, allow_nan=False))
        for r in latest
    }
    if len(values) != 1:
        return "conflict", None
    r = min(latest, key=lambda r: r.availability())
    if r.observed_at is None:
        return "missing_measurement_time", r
    if r.source is None:
        return "missing_source", r
    if (r.signal in HISTORY or r.signal in ("stays", "commitments")) and (
        r.observed_at != snapshot + timedelta(minutes=30 * r.slot)
    ):
        return "timestamp_mismatch", r
    if r.signal in CONFIG and r.observed_at > snapshot:
        return "configuration_after_snapshot", r
    if r.value is None:
        return "unknown", r
    if r.signal in CONTEXT:
        try:
            ContextGrid.model_validate(r.value).half_hours(cutoff)
        except ValueError:
            return "invalid_bulletin_grid", r
    return "available", r


def build_request(
    shift: Shift, capture: Capture, rows: dict[tuple[str, str, int], Receipt]
) -> ScenarioRequest:
    units = (shift.donor, shift.receiver)

    def value(uid: str, name: str, slot: int = 0) -> Any:
        return rows[uid, name, slot].value

    history = []
    for slot in range(-5, 1):
        history.append(
            {
                "at": capture.observed_at + timedelta(minutes=30 * slot),
                "available_at": max(
                    rows[uid, k, slot].availability() for uid in units for k in HISTORY
                ),
                "wards": {uid: {k: value(uid, k, slot) for k in HISTORY} for uid in units},
            }
        )
    stays: list[dict[str, Any]] = []
    commitments: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    for uid in units:
        for name, prop, group in (
            ("stays", "unit_id", stays),
            ("commitments", "source", commitments),
            ("outgoing_edges", "source", edges),
        ):
            values = value(uid, name)
            if not isinstance(values, list) or any(
                not isinstance(row, dict) or row.get(prop) != uid for row in values
            ):
                raise ValueError("List not explicitly attested for its own unit")
            if name != "outgoing_edges" and any(
                instant(datetime.fromisoformat(row["available_at"]))
                > rows[uid, name, 0].availability()
                for row in values
            ):
                raise ValueError("Member was not known at the census or commitment receipt")
            if name == "stays" and any(
                instant(datetime.fromisoformat(row["admitted_at"])) > capture.observed_at
                for row in values
            ):
                raise ValueError("Stay was admitted after the physical census")
            group.extend(values)
        if not isinstance(value(uid, "thresholds"), dict) or "minimum_nurses" not in value(
            uid, "thresholds"
        ):
            raise ValueError("Require an explicit donor floor, including an approved zero")
    return ScenarioRequest.model_validate(
        {
            "origin": {
                "hospital_id": shift.hospital_id,
                "at": capture.decision_at,
                "configuration_available_at": max(
                    rows[u, k, 0].availability() for u in units for k in CONFIG
                ),
                "wards": [{"id": u, **{k: value(u, k) for k in CONFIG[:3]}} for u in units],
                "edges": edges,
                "commitments": commitments,
                "history": history,
            },
            "context": {
                u: {
                    "source": "pilot-dated-bulletin",
                    "issued_at": max(rows[u, k, 0].availability() for k in CONTEXT),
                    **{
                        k: ContextGrid.model_validate(value(u, k)).half_hours(capture.decision_at)
                        for k in CONTEXT
                    },
                }
                for u in units
            },
            "thresholds": {u: value(u, "thresholds") for u in units},
            "stays": stays,
            "generate_plans": False,
        }
    )


def quantiles(values: list[float]) -> list[float] | None:
    return np.quantile(values, [0.5, 0.95]).tolist() if values else None


def inspect(
    shifts: list[Shift],
    captures: list[Capture],
    follows: list[LabeledShift],
    provenance: Literal["synthetic", "hospital"],
    invalid_captures: frozenset[tuple[str, str]] = frozenset(),
    invalid_follows: frozenset[tuple[str, str]] = frozenset(),
    *,
    concordance: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[ScenarioRequest]]:
    # The schedule is taken from a separate extraction, including shifts without any receipts.
    by_shift = {(s.hospital_id, s.shift_id): s for s in shifts}
    captured = {(c.hospital_id, c.shift_id): c for c in captures}
    truths: dict[tuple[str, str], list[Truth]] = defaultdict(list)
    for label in follows:
        truths[label.truth.hospital_id, label.shift_id].append(label.truth)
    if (
        len(by_shift) != len(shifts)
        or len(captured) != len(captures)
        or (concordance is None and len(truths) != len(follows))
        or captured.keys() & invalid_captures
        or (concordance is None and truths.keys() & invalid_follows)
        or (captured.keys() | truths.keys() | invalid_captures | invalid_follows) - by_shift.keys()
    ):
        raise ValueError("Duplicate keys or a capture/outcome absent from the independent schedule")
    if len({(c.hospital_id, c.decision_at) for c in captures}) != len(captures):
        raise ValueError("Two scheduled shifts cannot claim the same model issuance")
    signal_counts: dict[str, Counter[str]] = {k: Counter() for k in SIGNALS}
    signal_lags: dict[str, list[float]] = defaultdict(list)
    exclusions: Counter[str] = Counter()
    follow_counts: Counter[str] = Counter()
    concordance_counts: Counter[str] = Counter()
    issues: list[ScenarioRequest] = []
    feasible = 0
    loan_exclusions: Counter[str] = Counter()
    for key, shift in by_shift.items():
        capture = captured.get(key)
        units = (shift.donor, shift.receiver)
        selected = {}
        buckets: dict[tuple[str, str, int], list[Receipt]] = defaultdict(list)
        reason = None
        if capture is None:
            reason = "invalid_capture" if key in invalid_captures else "no_capture"
        elif (
            not shift.start <= capture.decision_at < shift.end
            or capture.observed_at > capture.decision_at
        ):
            reason = "clock_outside_window"
        else:
            for r in capture.receipts:
                if r.unit not in units:
                    raise ValueError("Capture contains a unit outside its scheduled pair")
                buckets[r.unit, r.signal, r.slot].append(r)
        for uid in units:
            for name in SIGNALS:
                for slot in range(-5, 1) if name in HISTORY else (0,):
                    row = None
                    if reason:
                        status = reason
                    else:
                        assert capture is not None
                        status, row = choose(
                            buckets[uid, name, slot], capture.decision_at, capture.observed_at
                        )
                    signal_counts[name][status] += 1
                    if row is not None:
                        if status in ("available", "late") and row.observed_at is not None:
                            signal_lags[name].append(
                                (row.availability() - row.observed_at).total_seconds() / 60
                            )
                        if status == "available":
                            selected[uid, name, slot] = row
        expected = len(units) * (6 * len(HISTORY) + len(SIGNALS) - len(HISTORY))
        if len(selected) != expected:
            exclusions[reason or "signal_incomplete"] += 1
            continue
        assert capture is not None
        try:
            req = build_request(shift, capture, selected)
        except (KeyError, TypeError, ValueError):
            exclusions["invalid_model_payload"] += 1
            continue
        delay = (shift.loan_start_at - capture.decision_at).total_seconds() / 60
        if delay < 0:
            loan_exclusions["start_already_passed"] += 1
        elif delay + shift.loan_minutes > 240:
            loan_exclusions["outside_horizon"] += 1
        else:
            loan = Move(
                source=shift.donor,
                target=shift.receiver,
                start_min=delay,
                end_min=delay + shift.loan_minutes,
                fte=shift.loan_fte,
            )
            try:
                req.check_plan((loan,))
            except ValueError:
                loan_exclusions["infeasible_declared_constraints"] += 1
            else:
                feasible += 1
                req = req.model_copy(
                    update={
                        "plans": (
                            Candidate(
                                id="pilot-nursing-loan",
                                moves=(loan,),
                                reference_at=capture.decision_at,
                            ),
                        )
                    }
                )
        issues.append(req)
        rows = truths.get(key, [])
        if req.steps != 8:
            raise ValueError("This intake and its coverage counters are H4 only")
        match = (
            H4Match("invalid")
            if key in invalid_follows
            else match_h4(
                rows,
                hospital_id=shift.hospital_id,
                origin=req.origin.at,
                units=set(units),
                delayed_capture=capture.observed_at != capture.decision_at,
                allow_h8=concordance is not None,
            )
        )
        if concordance is not None:
            concordance.append(
                audit_row(shift.shift_id, shift.hospital_id, req.origin.at, rows, match, provenance)
            )
            concordance_counts[match.status] += 1
        if match.status == "native_h4":
            truth = match.source
            assert truth is not None
            follow_counts["matched"] += 1
            receiver = shift.receiver
            initial = (
                truth.origin_observation.wards[receiver].waiting
                if truth.origin_observation
                else req.origin.history[-1].wards[receiver].waiting
            )
            if (
                max(initial, *(f.wards[receiver].waiting for f in truth.frames))
                < req.thresholds[receiver].queue_patients
            ):
                follow_counts["receiver_queue_below_in_all_observations"] += 1
        else:
            # A retrospective prefix never increments the native replay/coverage counters.
            follow_counts[match.status] += 1
    result: dict[str, Any] = {
        "provenance": provenance,
        "scheduled": len(shifts),
        "received_captures": len(captures) + len(invalid_captures),
        "valid_inputs": len(issues),
        "coverage": len(issues) / len(shifts) if shifts else None,
        "admissible_declared_loans": feasible,
        "loan_exclusions_at_decision": dict(loan_exclusions),
        "replayable_with_observed_followup": follow_counts["matched"],
        "input_exclusions": dict(exclusions),
        "followup_for_valid_inputs": dict(follow_counts),
        "signals": {
            k: {
                "expected": sum(v.values()),
                "status": dict(v),
                "measured_latency_n": len(signal_lags[k]),
                "source_latency_min_p50_p95": quantiles(signal_lags[k]),
            }
            for k, v in signal_counts.items()
        },
    }
    if concordance is not None:
        concordance.sort(key=lambda r: (r["hospital_id"], r["origin_at"], r["shift_id"]))
        result["h4_observation_concordance"] = {
            "valid_input_shifts": len(issues),
            "with_h4_observations": concordance_counts["native_h4"]
            + concordance_counts["h8_prefix_only"],
            "by_status": dict(concordance_counts),
        }
    return result, sorted(issues, key=lambda r: (r.origin.hospital_id, r.origin.at))


def inspect_public(path: Path) -> dict[str, Any]:
    # The Québec archive publishes one hourly row per ED, without in-hospital receiving units.
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = set(reader.fieldnames or ())
        if fields != {
            "facility_id",
            "ts_local",
            "waiting",
            "stretcher_occupancy_pct",
            "present",
            "facility_name",
            "region_code",
            "region_name",
            "slug",
        }:
            raise ValueError("Unrecognized public ED file")
        sites = set()
        rows = 0
        available = 0
        for row in reader:
            sites.add(row["facility_id"])
            rows += 1
            available += int(bool(row["waiting"].strip()))
    return {
        "provenance": "public_aggregate_quebec",
        "rows": rows,
        "emergency_facilities": len(sites),
        "rows_with_wait_for_first_assessment": available,
        "scheduled_internal_shifts": None,
        "coverage": None,
        "full_model_inputs": 0,
        "reason": (
            "Hourly ED aggregate; no internal unit pair, ward-bed queue, staffing, "
            "commitments or stay census."
        ),
    }


def save(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    qc = sub.add_parser("public-quebec")
    qc.add_argument("csv", type=Path)
    pilot = sub.add_parser("pilot")
    pilot.add_argument("calendar", type=Path)
    pilot.add_argument("captures", type=Path)
    pilot.add_argument("--followup", type=Path)
    pilot.add_argument(
        "--concordance-h4",
        type=Path,
        metavar="NEW.jsonl",
        help="Write a local audit of native H4 and eligible retrospective H8 prefixes",
    )
    pilot.add_argument(
        "--origins", type=Path, help="Optional local JSONL of contract-valid origins"
    )
    pilot.add_argument("--provenance", required=True, choices=("synthetic", "hospital"))
    ns = parser.parse_args()
    if ns.mode == "public-quebec":
        result = inspect_public(ns.csv)
    else:
        if ns.concordance_h4:
            if not ns.followup:
                parser.error("--concordance-h4 requires --followup")
            if ns.origins and ns.origins.resolve() == ns.concordance_h4.resolve():
                parser.error("Use distinct new files for origins and concordance")
            if ns.concordance_h4.exists() or (ns.origins and ns.origins.exists()):
                raise FileExistsError("A requested output already exists; choose new files")
        invalid_input: set[tuple[str, str]] = set()
        invalid_outcome: set[tuple[str, str]] = set()
        shifts = load_lines(ns.calendar, Shift)
        captures = load_lines(ns.captures, Capture, invalid_input)
        outcomes = load_lines(ns.followup, LabeledShift, invalid_outcome) if ns.followup else []
        audit: list[dict[str, Any]] | None = [] if ns.concordance_h4 else None
        result, requests = inspect(
            shifts,
            captures,
            outcomes,
            ns.provenance,
            frozenset(invalid_input),
            frozenset(invalid_outcome),
            concordance=audit,
        )
        if audit is not None:
            save(ns.concordance_h4, "".join(json.dumps(r, sort_keys=True) + "\n" for r in audit))
        if ns.origins:
            save(ns.origins, "".join(r.model_dump_json() + "\n" for r in requests))
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        print(f"Preflight failed: {error}", file=sys.stderr)
        sys.exit(1)
