"""One as-of commitment ledger shared by the bed and staffing engines.

Each revision is a full public report. effective_from/until delimit a contractual
allocation; started_at is an observed execution time, estimated_end an announced ETA.
The ledger retains closed requests and their effects separately. Projection limits
identify facts retained by the ledger that a native forecast cannot represent.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, field_validator, model_validator

from hospitalos.decision_support.contracts import (
    Distribution,
    Provenance,
    PublicSnapshot,
    StaffShift,
)
from hospitalos.decision_support.snapshot import sha
from hospitalos.hybrid.models import State, compatible
from hospitalos.hybrid.scenarios import BedAdmissions

from .contract import Closed, Identifier, instant


class CommitmentRevision(Closed):
    hospital_id: Identifier
    commitment_id: Identifier
    effect_id: Identifier
    version: Annotated[StrictInt, Field(ge=1)]
    source: Identifier
    event_at: datetime
    available_at: datetime
    requested_at: datetime
    kind: Literal[
        "bed_reservation",
        "transport",
        "planned_departure",
        "cleaning",
        "reinforcement",
        "temporary_capacity",
    ]
    unit_id: Identifier
    resource_id: Identifier
    subject_id: Identifier | None = None
    source_unit_id: Identifier | None = None
    skill: Literal["IDE", "AS"] | None = None
    status: Literal["requested", "confirmed", "in_progress", "completed", "cancelled", "failed"]
    effect_state: Literal["planned", "active", "ended", "revoked"] = "planned"
    effective_from: datetime
    effective_until: datetime | None = None
    started_at: datetime | None = None
    estimated_end: datetime | None = None
    requested: Annotated[StrictInt, Field(ge=0)] = 1
    confirmed: Annotated[StrictInt, Field(ge=0)] = 0
    realized: Annotated[StrictInt, Field(ge=0)] = 0
    staff_ids: tuple[Identifier, ...] = ()

    @field_validator(
        "event_at",
        "available_at",
        "requested_at",
        "effective_from",
        "effective_until",
        "started_at",
        "estimated_end",
    )
    @classmethod
    def clocks(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.effect_state == "active" and self.effective_from > self.event_at:
            raise ValueError("An active effect requires an observed start by the event time")
        if not self.requested_at <= self.event_at <= self.available_at:
            raise ValueError("Expected requested_at <= event_at <= available_at")
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("Empty validity window")
        if self.started_at is not None and self.started_at > self.event_at:
            raise ValueError("An observed start cannot be in the future")
        if self.realized and self.effective_from > self.event_at:
            raise ValueError("An observed realization cannot start in the future")
        if (
            self.kind in ("planned_departure", "bed_reservation", "transport")
            and not self.subject_id
        ):
            raise ValueError("A patient or stay identity is required")
        if self.kind != "reinforcement" and max(self.confirmed, self.realized) > 1:
            raise ValueError("One physical bed, process or patient allocation per effect")
        if self.kind == "temporary_capacity" and self.effective_until is None:
            raise ValueError("A temporary capacity requires an expiry")
        if self.kind == "reinforcement" and (not self.skill or self.effective_until is None):
            raise ValueError("Staff allocation requires skill and end")
        if self.staff_ids and (
            self.kind != "reinforcement"
            or len(set(self.staff_ids)) != len(self.staff_ids)
            or len(self.staff_ids) != self.realized
        ):
            raise ValueError("Named present staff must be distinct and match the observed quantity")
        if self.kind == "cleaning" and self.effect_state == "active" and self.started_at is None:
            raise ValueError("An active cleaning requires its observed start")
        return self

    def terminated(self) -> bool:
        return self.effect_state in ("ended", "revoked") or (
            self.status in ("cancelled", "failed") and self.effect_state != "active"
        )

    def applies_at(self, at: datetime) -> bool:
        t = instant(at)
        return (
            self.available_at <= t
            and not self.terminated()
            and self.effective_from <= t
            and (self.effective_until is None or t < self.effective_until)
        )


class CommitmentState(Closed):
    hospital_id: Identifier
    as_of: datetime
    commitments: tuple[CommitmentRevision, ...]
    # An explicit end may arrive after actual opening. Keep the observed fact
    # even if the newest full revision reports zero *current* capacity.
    activated_capacity_effects: tuple[Identifier, ...]
    fingerprint: str

    @field_validator("as_of")
    @classmethod
    def clock(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def canonical_state(self) -> Self:
        keys = [r.effect_id for r in self.commitments]
        if keys != sorted(set(keys)):
            raise ValueError("Expected one canonical row per effect, ordered by identity")
        if any(
            r.hospital_id != self.hospital_id or r.available_at > self.as_of
            for r in self.commitments
        ):
            raise ValueError("Commitment outside hospital or observation cutoff")
        capacities = {r.effect_id for r in self.commitments if r.kind == "temporary_capacity"}
        active = self.activated_capacity_effects
        if tuple(sorted(set(active))) != active or set(active) - capacities:
            raise ValueError("Invalid activation history")
        if self.fingerprint != _ledger_digest(
            self.hospital_id, self.as_of, self.commitments, active
        ):
            raise ValueError("Commitment fingerprint mismatch")
        _check_exclusive_claims(self.commitments, self.as_of)
        return self


def _check_exclusive_claims(rows: tuple[CommitmentRevision, ...], origin: datetime) -> None:
    # Multiple requests for one resource are possible. Confirming two exclusive
    # allocations for an overlapping future/current window is contradictory.
    claims: dict[tuple[str, str | None], list[CommitmentRevision]] = {}
    for row in rows:
        if row.terminated() or (row.effective_until is not None and row.effective_until <= origin):
            continue
        if not (row.confirmed or row.realized or row.effect_state == "active"):
            continue
        keys: list[tuple[str, str | None]]
        if row.kind == "reinforcement":
            keys = [("staff", staff) for staff in row.staff_ids]
            if row.confirmed == 1 and not row.staff_ids:
                keys.append(("staff", row.resource_id))
        elif row.kind == "bed_reservation":
            keys = [("reserved_bed", row.resource_id), ("reserved_for", row.subject_id)]
        elif row.kind in ("planned_departure", "transport"):
            keys = [(row.kind, row.subject_id)]
        else:
            keys = [(row.kind, row.resource_id)]
        for key in keys:
            for other in claims.get(key, ()):
                if (row.effective_until is None or other.effective_from < row.effective_until) and (
                    other.effective_until is None or row.effective_from < other.effective_until
                ):
                    raise ValueError(f"Overlapping commitments for {key}")
            claims.setdefault(key, []).append(row)


def _ledger_digest(
    hospital_id: str,
    origin: datetime,
    rows: tuple[CommitmentRevision, ...],
    activations: tuple[str, ...],
) -> str:
    return sha(
        [hospital_id, origin.isoformat(), [r.model_dump(mode="json") for r in rows], activations]
    )


def replay_commitments(
    revisions: Iterable[CommitmentRevision], hospital_id: str, as_of: datetime
) -> CommitmentState:
    """Replay full public revisions, filtering unavailable evidence before conflict checks."""
    t = instant(as_of)
    reports: dict[tuple[str, int], CommitmentRevision] = {}
    owners: dict[str, tuple[str | None, ...]] = {}
    for r in revisions:
        if r.available_at > t or r.hospital_id != hospital_id:
            continue
        r = CommitmentRevision.model_validate(r.model_dump())
        owner = (r.commitment_id, r.kind, r.subject_id, r.resource_id, r.unit_id, r.source_unit_id)
        if owners.setdefault(r.effect_id, owner) != owner:
            raise ValueError(f"Conflicting ownership of effect {r.effect_id}")
        key = r.effect_id, r.version
        old = reports.get(key)
        if old:
            ignore = {"available_at", "source"}
            if old.model_dump(exclude=ignore) != r.model_dump(exclude=ignore):
                raise ValueError(f"Conflicting contents for {key}")
            if (old.available_at, old.source) <= (r.available_at, r.source):
                continue
        reports[key] = r
    latest = {effect: reports[effect, v] for effect, v in sorted(reports)}
    rows = tuple(latest.values())
    activated = tuple(
        sorted(
            {
                r.effect_id
                for r in reports.values()
                if r.kind == "temporary_capacity"
                and (r.realized > 0 or r.started_at is not None or r.effect_state == "active")
            }
        )
    )
    return CommitmentState(
        hospital_id=hospital_id,
        as_of=t,
        commitments=rows,
        activated_capacity_effects=activated,
        fingerprint=_ledger_digest(hospital_id, t, rows, activated),
    )


class ProjectionLimit(Closed):
    engine: Literal["hybrid", "staffing"]
    commitment_id: str
    effect_id: str
    code: str
    blocking: bool = True


@dataclass(frozen=True)
class EngineProjection:
    ledger: CommitmentState
    hybrid: State
    staffing: tuple[PublicSnapshot, ...]
    hybrid_changes: tuple[BedAdmissions, ...]
    unsupported: tuple[ProjectionLimit, ...]
    _source_hybrid: State = field(repr=False)
    _source_staffing: tuple[PublicSnapshot, ...] = field(repr=False)

    def replay(self, ledger: CommitmentState) -> EngineProjection:
        """Rebuild from original observations after a same-origin correction."""
        return project_network_commitments(ledger, self._source_hybrid, self._source_staffing)


def project_network_commitments(
    ledger: CommitmentState, hybrid_state: State, snapshots: tuple[PublicSnapshot, ...]
) -> EngineProjection:
    """Project all units together; raw native inputs must come from the ledger origin.

    The native engines still have different capabilities. Callers must consume the
    returned admission changes and check limits for the outcome they forecast.
    """
    ledger = CommitmentState.model_validate(ledger.model_dump())
    t = ledger.as_of
    if hybrid_state.hospital_id != ledger.hospital_id or hybrid_state.at != t:
        raise ValueError("Cross-hospital or cross-origin hybrid state")
    units = {u.id: u for u in hybrid_state.units}
    h24 = {s.unit.unit_id: s for s in snapshots}
    if len(h24) != len(snapshots) or any(
        s.as_of != t or s.unit.unit_id not in units for s in snapshots
    ):
        raise ValueError("Unknown/duplicate unit or cross-origin staffing input")
    beds = {b.id: b for b in hybrid_state.beds}
    for unit_id, snapshot in h24.items():
        for public_bed in snapshot.beds:
            bed = beds.get(public_bed.bed_id)
            if bed is None:
                continue
            public_status = "dirty" if public_bed.status == "cleaning" else public_bed.status
            if bed.unit_id != unit_id or (
                "unknown" not in (public_status, bed.state) and public_status != bed.state
            ):
                raise ValueError(f"Contradictory native bed state or unit: {bed.id}")
        for native_stay in snapshot.stays:
            bed = beds.get(native_stay.bed_id or "")
            if bed and (
                bed.unit_id != unit_id
                or (bed.state != "unknown" and bed.occupant != native_stay.stay_id)
            ):
                raise ValueError(f"Contradictory native occupant: {bed.id}")
    patients = {p.id: p for p in hybrid_state.patients}
    logistics = {d.id: d for d in hybrid_state.discharges}
    pools = {pool.id: pool for pool in hybrid_state.pools}
    limits: list[ProjectionLimit] = []
    changes: list[BedAdmissions] = []

    def limit(
        r: CommitmentRevision,
        engine: Literal["hybrid", "staffing"],
        code: str,
        blocking: bool = True,
    ) -> None:
        limits.append(
            ProjectionLimit(
                engine=engine,
                commitment_id=r.commitment_id,
                effect_id=r.effect_id,
                code=code,
                blocking=blocking,
            )
        )

    def gate(r: CommitmentRevision, bed_id: str, end: datetime) -> None:
        seconds = (end - t).total_seconds()
        if seconds > 86400:
            return
        if seconds > 0 and seconds % 60:
            limit(r, "hybrid", "subminute_gate_unrepresentable")
            return
        # At origin an occupied bed cannot be allocated. Earliest native completion
        # is minute one and admission closures are processed before completions.
        changes.append(
            BedAdmissions(
                id="s0t-" + sha([r.effect_id, "end"])[:32],
                minute=max(1, int(seconds // 60)),
                bed_id=bed_id,
                admissions_open=False,
            )
        )

    # Release expired assignments before projecting active replacements.
    def ended_at_origin(r: CommitmentRevision) -> bool:
        return r.terminated() or (r.effective_until is not None and r.effective_until <= t)

    for r in sorted(ledger.commitments, key=lambda row: not ended_at_origin(row)):
        if r.unit_id not in units:
            raise ValueError(f"Unknown destination unit {r.unit_id}")
        if r.source_unit_id is not None and r.source_unit_id not in units:
            raise ValueError(f"Unknown source unit {r.source_unit_id}")
        s = h24.get(r.unit_id)
        active = r.applies_at(t)
        ended = ended_at_origin(r)
        if s is None:
            limit(r, "staffing", "staffing_snapshot_missing")
        if r.kind == "reinforcement":
            assert r.effective_until is not None and r.skill is not None
            if ended:
                if (
                    s
                    and r.terminated()
                    and r.effective_until > t
                    and any(
                        shift.skill == r.skill
                        and shift.start < r.effective_until
                        and t < shift.end
                        and (not r.staff_ids or shift.staff_id in r.staff_ids)
                        for shift in s.shifts
                    )
                ):
                    # StaffShift carries a person's identity but no commitment id to
                    # distinguish this allocation from an independent roster entry.
                    limit(r, "staffing", "ended_staffing_requires_reconciliation")
                continue
            limit(r, "hybrid", "staffing_to_beds_rule_required")
            if r.confirmed > r.realized:
                limit(r, "staffing", "confirmation_is_not_presence", False)
            if s and active and r.realized:
                if not r.staff_ids:
                    limit(r, "staffing", "present_staff_identities_missing")
                    continue
                assert r.skill is not None and r.effective_until is not None
                if any(
                    v.minute or v.second or v.microsecond
                    for v in (r.effective_from, r.effective_until)
                ):
                    limit(r, "staffing", "subhour_staff_presence_unrepresentable")
                shifts = list(s.shifts)
                for staff_id in r.staff_ids:
                    overlap = [
                        shift
                        for snap in h24.values()
                        for shift in snap.shifts
                        if shift.staff_id == staff_id
                        and shift.start < r.effective_until
                        and r.effective_from < shift.end
                    ]
                    covered = [
                        shift
                        for shift in s.shifts
                        if shift in overlap
                        and shift.skill == r.skill
                        and shift.start <= r.effective_from
                        and shift.end >= r.effective_until
                    ]
                    if overlap:
                        if len(overlap) != 1 or len(covered) != 1:
                            limit(r, "staffing", "overlapping_staff_assignment")
                        continue
                    shifts.append(
                        StaffShift(
                            staff_id=staff_id,
                            skill=r.skill,
                            start=r.effective_from,
                            end=r.effective_until,
                            status="confirmed",
                        )
                    )
                h24[r.unit_id] = s.model_copy(update={"shifts": tuple(shifts)})
        elif r.kind == "transport":
            d = logistics.get(r.subject_id or "")
            if ended:
                if d and d.transport_requested:
                    limit(r, "hybrid", "transport_end_requires_reconciliation")
                continue
            limit(r, "staffing", "transport_booking_calendar_required")
            person = patients.get(r.subject_id or "")
            patient_bed = beds.get(person.bed_id or "") if person else None
            pool = pools.get(r.resource_id)
            if (
                d is None
                or d.transport_required is not True
                or d.transport_pool_id != r.resource_id
                or person is None
                or person.status != "admitted"
                or patient_bed is None
                or patient_bed.unit_id != r.unit_id
                or patient_bed.occupant != person.id
                or pool is None
                or pool.resource != "transport"
                or r.unit_id not in pool.unit_ids
            ):
                limit(r, "hybrid", "transport_subject_or_resource_mismatch")
                continue
            logistics[d.id] = d.model_copy(update={"transport_requested": True})
            limit(r, "hybrid", "booked_transport_window_required")
        elif r.kind == "planned_departure":
            if not ended:
                limit(r, "hybrid", "departure_schedule_unrepresentable")
            if s:
                stays = {p.stay_id: p for p in s.stays}
                stay = stays.get(r.subject_id or "")
                if stay is None:
                    limit(r, "staffing", "stay_missing")
                    continue
                native = stay.provenance.get("planned_departure")
                if ended:
                    if stay.planned_departure is not None:
                        if (
                            native
                            and native.obs_id == r.effect_id
                            and native.event_time <= r.event_at
                            and native.available_at <= r.available_at
                        ):
                            provenance = dict(stay.provenance)
                            provenance.pop("planned_departure")
                            stays[stay.stay_id] = stay.model_copy(
                                update={"planned_departure": None, "provenance": provenance}
                            )
                            h24[r.unit_id] = s.model_copy(update={"stays": tuple(stays.values())})
                        else:
                            limit(r, "staffing", "ended_departure_requires_reconciliation")
                    continue
                if not r.confirmed and r.effect_state != "active":
                    continue
                prov = Provenance(
                    obs_id=r.effect_id,
                    source=r.source,
                    event_time=r.event_at,
                    available_at=r.available_at,
                )
                if (
                    native
                    and stay.planned_departure != r.effective_from
                    and (
                        native.event_time > r.event_at
                        or native.available_at > r.available_at
                        or native.event_time == r.event_at
                        and native.obs_id != r.effect_id
                    )
                ):
                    limit(r, "staffing", "newer_or_conflicting_departure_plan")
                    continue
                if (
                    native
                    and stay.planned_departure == r.effective_from
                    and native.event_time >= r.event_at
                ):
                    continue
                stays[stay.stay_id] = stay.model_copy(
                    update={
                        "planned_departure": r.effective_from,
                        "provenance": {**stay.provenance, "planned_departure": prov},
                    }
                )
                h24[r.unit_id] = s.model_copy(update={"stays": tuple(stays.values())})
        else:
            bed = beds.get(r.resource_id)
            sb = next((b for b in s.beds if b.bed_id == r.resource_id), None) if s else None
            if bed is None or bed.unit_id != r.unit_id:
                limit(r, "hybrid", "bed_missing_or_wrong_unit")
                continue
            if r.kind == "bed_reservation":
                if ended:
                    if bed.reserved_for == r.subject_id:
                        beds[bed.id] = bed.model_copy(update={"reserved_for": None})
                    continue
                if not r.confirmed and r.effect_state != "active":
                    continue
                limit(r, "staffing", "bed_reservation_unrepresentable")
                if not active:
                    limit(r, "hybrid", "future_bed_reservation_unrepresentable")
                    continue
                person = patients.get(r.subject_id or "")
                if bed.occupant == r.subject_id and person and person.status == "admitted":
                    continue
                occupied_or_reserved = sum(
                    b.unit_id == r.unit_id
                    and (b.occupant is not None or b.reserved_for is not None)
                    for b in beds.values()
                )
                staffed = units[r.unit_id].staffed_beds
                if (
                    not person
                    or person.status != "waiting"
                    or bed.state != "clean"
                    or not compatible(person, bed)
                    or bed.reserved_for not in (None, r.subject_id)
                    or (
                        bed.reserved_for is None
                        and (staffed is None or occupied_or_reserved >= staffed)
                    )
                    or any(b.id != bed.id and b.reserved_for == r.subject_id for b in beds.values())
                ):
                    limit(r, "hybrid", "reservation_conflict")
                    continue
                beds[bed.id] = bed.model_copy(update={"reserved_for": r.subject_id})
                if r.effective_until:
                    limit(r, "hybrid", "reservation_expiry_requires_refresh")
            elif r.kind == "cleaning":
                if ended:
                    if bed.state == "dirty" and (
                        r.status == "completed" or r.effect_state == "active"
                    ):
                        limit(r, "hybrid", "cleaning_completion_requires_observed_bed_state")
                    if (
                        sb
                        and sb.status in ("dirty", "cleaning")
                        and (r.status == "completed" or r.effect_state == "active")
                    ):
                        limit(r, "staffing", "cleaning_completion_requires_observed_bed_state")
                    continue
                if not active or r.effect_state != "active":
                    limit(r, "hybrid", "scheduled_cleaning_unrepresentable")
                    limit(r, "staffing", "scheduled_cleaning_unrepresentable")
                    continue
                limit(r, "hybrid", "in_progress_cleaning_unrepresentable")
                if s:
                    if not sb or sb.status not in ("dirty", "cleaning") or bed.state == "occupied":
                        limit(r, "staffing", "cleaning_state_conflict")
                        continue
                    if not r.estimated_end or r.estimated_end <= t:
                        limit(r, "staffing", "residual_cleaning_estimate_required")
                        continue
                    if (
                        sb.provenance.event_time > r.event_at
                        or sb.provenance.available_at > r.available_at
                    ):
                        limit(r, "staffing", "newer_native_cleaning_observation")
                        continue
                    remain = ceil((r.estimated_end - t).total_seconds() / 3600)
                    prov = Provenance(
                        obs_id=r.effect_id,
                        source=r.source,
                        event_time=r.event_at,
                        available_at=r.available_at,
                    )
                    new = sb.model_copy(
                        update={
                            "status": "cleaning",
                            "cleaning": Distribution(support=(remain,), weights=(1,)),
                            "provenance": prov,
                        }
                    )
                    h24[r.unit_id] = s.model_copy(
                        update={
                            "beds": tuple(new if b == sb else b for b in s.beds),
                            "issues": tuple(
                                i for i in s.issues if i != f"cleaning_duration_unknown:{bed.id}"
                            ),
                        }
                    )
            elif r.kind == "temporary_capacity":
                assert r.effective_until is not None
                was_open = r.effect_id in ledger.activated_capacity_effects
                if ended and any(
                    other.effect_id != r.effect_id
                    and other.kind == "temporary_capacity"
                    and other.resource_id == r.resource_id
                    and other.applies_at(t)
                    and other.effect_id in ledger.activated_capacity_effects
                    for other in ledger.commitments
                ):
                    continue
                if ended and not was_open:
                    continue
                if not ended and not was_open:
                    if r.confirmed:
                        limit(r, "hybrid", "opening_requires_observed_bed_state")
                        limit(r, "staffing", "opening_requires_observed_bed_state")
                    continue
                if not ended and (r.effective_from > t or bed.state == "closed"):
                    limit(r, "hybrid", "opening_requires_observed_bed_state")
                    limit(r, "staffing", "opening_requires_observed_bed_state")
                    continue
                if not ended or bed.occupant:
                    gate(r, bed.id, t if ended else r.effective_until)
                else:
                    beds[bed.id] = bed.model_copy(update={"state": "closed", "reserved_for": None})
                if s and ended and sb and sb.status != "occupied":
                    new = sb.model_copy(update={"status": "closed"})
                    h24[r.unit_id] = s.model_copy(
                        update={"beds": tuple(new if b == sb else b for b in s.beds)}
                    )
                else:
                    limit(r, "staffing", "close_to_new_admissions_unrepresentable")
    hybrid = hybrid_state.model_copy(
        update={"beds": tuple(beds.values()), "discharges": tuple(logistics.values())}
    )
    if hybrid != hybrid_state:
        hybrid = hybrid.model_copy(
            update={
                "fingerprint": sha(
                    [
                        hybrid_state.fingerprint,
                        ledger.fingerprint,
                        hybrid.model_dump(mode="json", exclude={"fingerprint"}),
                    ]
                )
            }
        )
    projected = []
    for initial in snapshots:
        snap = h24[initial.unit.unit_id]
        if snap != initial:
            digest = sha(
                [
                    initial.fingerprint,
                    ledger.fingerprint,
                    snap.model_dump(mode="json", exclude={"fingerprint", "snapshot_id"}),
                ]
            )
            snap = snap.model_copy(
                update={"fingerprint": digest, "snapshot_id": "snap-" + digest[:12]}
            )
        projected.append(snap)
    return EngineProjection(
        ledger, hybrid, tuple(projected), tuple(changes), tuple(limits), hybrid_state, snapshots
    )
