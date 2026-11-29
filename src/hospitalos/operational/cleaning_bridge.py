"""Bind an observed ongoing cleaning's remaining work to the H24 public simulator.

The native cleaning_remaining primitive draws integer hours once for the existing
job. A future announced ETA already projected by S0t takes priority. Otherwise
a fully identified residual law can resolve exactly that missing ETA. The H24
snapshot cannot express censoring, so no extrapolation or tail renormalization
is allowed. The other native engine retains its own projection limits.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from fractions import Fraction
from math import gcd
from typing import Literal

from hospitalos.decision_support.contracts import BedState, Distribution, Provenance
from hospitalos.decision_support.snapshot import sha

from .commitments import CommitmentRevision, EngineProjection
from .contract import Closed
from .event_forecasts import EventDistribution, EventForecastModel

_MISSING = "residual_cleaning_estimate_required"


class CleaningBinding(Closed):
    unit_id: str
    bed_id: str
    commitment_id: str
    effect_id: str
    started_at: datetime
    estimated_end: datetime | None
    source: Literal["announced_eta", "native_residual", "learned_residual", "native_unchanged"]
    reason: str
    fit_as_of: datetime | None = None
    support: int | None = None
    tail_probability: float | None = None
    native_hours: Distribution | None = None


def _hour_law(law: EventDistribution) -> tuple[Distribution | None, str]:
    if law.status != "ok" or law.tail_probability != 0:
        return None, law.reason
    # Every public PMF value is a binary float. Pool its exact binary rational
    # mass within each hour; the native integer weights preserve these ratios.
    masses: dict[int, Fraction] = defaultdict(Fraction)
    for minutes, prob in zip(law.values, law.probabilities, strict=True):
        if prob > 0:
            # Source datetimes have microsecond resolution. Restore it before
            # applying the ceiling: float subtraction can yield 60+epsilon.
            micros = round(minutes * 60_000_000)
            hours = -(-micros // 3_600_000_000)
            masses[hours] += Fraction(prob)
    if len(masses) > 12:  # fixed upper bound in the native Distribution schema
        return None, "too_many_native_hours"
    denominator = max(m.denominator for m in masses.values())  # all are powers of two
    weights = [int(m * denominator) for m in masses.values()]
    common = gcd(*weights)
    return Distribution(support=tuple(masses), weights=tuple(w // common for w in weights)), ""


def _bind_one(
    row: CommitmentRevision,
    origin: datetime,
    bed: BedState | None,
    original: BedState | None,
    limits: set[str],
    model: EventForecastModel,
) -> tuple[CleaningBinding, BedState | None]:
    assert row.started_at is not None  # validated for every active cleaning
    binding = CleaningBinding(
        unit_id=row.unit_id,
        bed_id=row.resource_id,
        commitment_id=row.commitment_id,
        effect_id=row.effect_id,
        started_at=row.started_at,
        estimated_end=row.estimated_end,
        source="native_unchanged",
        reason="",
        native_hours=bed.cleaning if bed and bed.status == "cleaning" else None,
    )
    blockers = limits - {_MISSING}
    if blockers or bed is None or bed.status not in {"cleaning", "dirty"}:
        reason = ",".join(sorted(blockers)) if blockers else "cleaning_state_conflict"
        return binding.model_copy(update={"reason": reason}), None
    if row.estimated_end and row.estimated_end > origin:
        if (
            bed.status == "cleaning"
            and bed.provenance.obs_id == row.effect_id
            and bed.cleaning is not None
        ):
            return binding.model_copy(update={"source": "announced_eta"}), None
        return binding.model_copy(update={"reason": "announced_eta_not_projected"}), None
    newer_native = (
        bed.provenance.event_time > row.event_at or bed.provenance.available_at > row.available_at
    )
    # A residual already measured at this origin takes priority over learning.
    # The raw source distinguishes it from a law applied by a previous call.
    # An old residual distribution has no automatic interpretation at this age.
    if (
        original is not None
        and original.status == "cleaning"
        and original.cleaning is not None
        and original.provenance.event_time == origin
        and original.provenance.available_at <= origin
        and (not newer_native or original.provenance.obs_id == row.effect_id)
        and bed == original
    ):
        return binding.model_copy(update={"source": "native_residual"}), bed
    if newer_native:
        return binding.model_copy(update={"reason": "newer_native_cleaning_observation"}), None
    # Only the public generic cleaning context is defined on a commitment. Do
    # not borrow another unit, hospital or unobserved conditioning category.
    law = model.predict(
        "cleaning",
        row.unit_id,
        hospital_id=row.hospital_id,
        as_of=origin,
        started_at=row.started_at,
    )
    native, reason = _hour_law(law)
    binding = binding.model_copy(
        update={
            "reason": reason,
            "support": law.support,
            "tail_probability": law.tail_probability,
            "fit_as_of": model.fit_as_of,
        }
    )
    if native is None:
        return binding, None
    provenance = Provenance(
        obs_id=row.effect_id,
        source=row.source,
        event_time=row.event_at,
        available_at=row.available_at,
    )
    new = bed.model_copy(
        update={"status": "cleaning", "cleaning": native, "provenance": provenance}
    )
    return binding.model_copy(update={"source": "learned_residual", "native_hours": native}), new


def apply_cleaning_forecasts(
    p: EngineProjection, model: EventForecastModel
) -> tuple[EngineProjection, tuple[CleaningBinding, ...]]:
    """Apply eligible active effects, preserving the ledger and unaffected inputs."""
    origin = p.ledger.as_of
    if model.fit_as_of > origin:
        raise ValueError("Training receipt cutoff is later than forecast origin")
    beds = {(s.unit.unit_id, b.bed_id): b for s in p.staffing for b in s.beds}
    raw_beds = {(s.unit.unit_id, b.bed_id): b for s in p._source_staffing for b in s.beds}
    limits: dict[str, set[str]] = defaultdict(set)
    for limit in p.unsupported:
        if limit.engine == "staffing" and limit.blocking:
            limits[limit.effect_id].add(limit.code)
    changes: dict[str, dict[str, BedState]] = defaultdict(dict)
    physical = {(bed.unit_id, bed.id): bed for bed in p.hybrid.beds}
    resolved = set()
    bindings = []
    for row in p.ledger.commitments:
        if row.kind != "cleaning" or row.effect_state != "active" or not row.applies_at(origin):
            continue
        key = row.unit_id, row.resource_id
        blockers = limits[row.effect_id].copy()
        if key not in physical or physical[key].state not in {"dirty", "unknown"}:
            blockers.add("cleaning_state_conflict")
        binding, bed = _bind_one(row, origin, beds.get(key), raw_beds.get(key), blockers, model)
        bindings.append(binding)
        if bed:
            resolved.add(row.effect_id)
            changes[row.unit_id][row.resource_id] = bed
    if not changes:
        return p, tuple(bindings)
    projected = []
    for s in p.staffing:
        local = changes.get(s.unit.unit_id)
        if local:
            issues = {f"cleaning_duration_unknown:{bed_id}" for bed_id in local}
            updated = s.model_copy(
                update={
                    "beds": tuple(local.get(b.bed_id, b) for b in s.beds),
                    "issues": tuple(i for i in s.issues if i not in issues),
                }
            )
            if updated != s:
                digest = sha(
                    [
                        p.ledger.fingerprint,
                        updated.model_dump(mode="json", exclude={"fingerprint", "snapshot_id"}),
                    ]
                )
                s = updated.model_copy(
                    update={"fingerprint": digest, "snapshot_id": "snap-" + digest[:12]}
                )
        projected.append(s)
    unsupported = tuple(
        lim
        for lim in p.unsupported
        if not (lim.engine == "staffing" and lim.effect_id in resolved and lim.code == _MISSING)
    )
    return replace(p, staffing=tuple(projected), unsupported=unsupported), tuple(bindings)
