"""Reconcile validated factual windows; never relabel a forecast or an executed plan."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from hospitalos.latent_world.observations import Truth


@dataclass(frozen=True)
class H4Match:
    status: str
    source: Truth | None = None


def match_h4(
    rows: Sequence[Truth],
    *,
    hospital_id: str,
    origin: datetime,
    units: set[str],
    delayed_capture: bool,
    allow_h8: bool,
) -> H4Match:
    """Inputs have already passed Truth's full H4/H8 clock and receipt validation."""
    if not rows:
        return H4Match("missing")
    by_length = {len(row.frames): row for row in rows}
    if len(by_length) != len(rows):
        return H4Match("duplicate_horizon")
    if not by_length.keys() <= ({8, 16} if allow_h8 else {8}):
        return H4Match("mismatch")
    if any(
        row.hospital_id != hospital_id
        or row.origin_at != origin
        or any(set(frame.wards) != units for frame in row.frames)
        or (row.origin_observation is not None and set(row.origin_observation.wards) != units)
        for row in rows
    ):
        return H4Match("mismatch")
    native, long = by_length.get(8), by_length.get(16)
    if native is not None and long is not None:
        # Two observations of the same shift must agree through H4, including receipt times.
        # No action anywhere in H8 also rules out a documented new action in H4.
        native_active = native.new_action_during_followup is True or (
            native.executed_plan_id is not None and native.executed_plan_id != "no_op"
        )
        long_inactive = long.new_action_during_followup is False or long.executed_plan_id == "no_op"
        if (
            native.frames != long.frames[:8]
            or (
                native.origin_observation is not None
                and long.origin_observation is not None
                and native.origin_observation != long.origin_observation
            )
            or (native_active and long_inactive)
        ):
            return H4Match("conflicting_h4_h8")
    source = native if native is not None else long
    assert source is not None
    if delayed_capture and source.origin_observation is None:
        return H4Match("missing_decision_state_for_onset")
    if native is not None:
        return H4Match("native_h4", native)
    if any(v is not None for v in (source.forecast_id, source.bundle_id, source.executed_plan_id)):
        return H4Match("h8_bound_to_forecast_or_plan")
    if source.new_action_during_followup is not False:
        # The H8 flag has no execution timestamp: never infer in which half an action occurred.
        return H4Match("h8_exposure_not_proven_no_action")
    return H4Match("h8_prefix_only", source)


def audit_row(
    shift_id: str,
    hospital_id: str,
    origin: datetime,
    rows: Sequence[Truth],
    match: H4Match,
    provenance: Literal["hospital", "synthetic"],
) -> dict[str, Any]:
    sources = []
    for row in rows:
        data = json.dumps(row.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        received = max(f.available_at for f in row.frames)
        if row.origin_observation is not None:
            received = max(received, row.origin_observation.available_at)
        sha = hashlib.sha256(data.encode()).hexdigest()
        sources.append((len(row.frames) // 2, sha, received.isoformat()))
    record: dict[str, Any] = {
        "format": "h4-observation-concordance-v1",
        "use": "retrospective_observations_only",
        "declared_provenance": provenance,
        "shift_id": shift_id,
        "hospital_id": hospital_id,
        "origin_at": origin.isoformat(),
        "target_horizon_hours": 4,
        "status": match.status,
        "sources": [
            {"hours": h, "truth_sha256": sha, "observations_complete_not_before": receipt}
            for h, sha, receipt in sorted(sources)
        ],
    }
    if match.source is not None:
        # Export only the measured H4 observations. The audit envelope is deliberately not Truth.
        source = match.source
        record["selected_source_hours"] = len(source.frames) // 2
        record["origin_observation"] = (
            source.origin_observation.model_dump(mode="json") if source.origin_observation else None
        )
        record["frames"] = [f.model_dump(mode="json") for f in source.frames[:8]]
    return record
