"""Paired draws from complete historical blocks sharing the observable staffing context.

A workload label is the total required staff-minutes for a unit/skill/hour. Its context
must come from the historical block's origin snapshot, including later hours in that block.
Attendance is the full-slot outcome for one identified person.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, StrictInt

from hospitalos.decision_support.contracts import PublicSnapshot, Skill
from hospitalos.decision_support.resources import covers, lender_capacities, roster_known
from hospitalos.decision_support.snapshot import canonical, load_profile, sha

from .admission_guard import AdmissionGuard
from .cleaning_bridge import CleaningBinding
from .commitments import CommitmentState
from .contract import Closed
from .event_forecasts import EventRecord, visible_records
from .network_dynamics import (
    CoverageCell,
    MobileRealization,
    NetworkAssessment,
    NetworkOrigin,
    NetworkScenario,
    StaffingPlan,
    assess_network,
    select_staffing_plan,
)
from .patient_workload import WardPatientWorkload, combine_with_background, native_workload
from .placement import WardPlacementPolicy

HOUR = timedelta(hours=1)
PARIS = ZoneInfo("Europe/Paris")
WorkKey = tuple[str, Skill, int]
HistoricalKey = tuple[str, str, str, datetime, datetime | None]


class StaffingOptions(Closed):
    workload_mode: Literal["historical_total", "h24_plus_background"] = "historical_total"
    origin: NetworkOrigin
    plans: Annotated[tuple[StaffingPlan, ...], Field(max_length=32)]
    travel_hours: dict[str, Annotated[StrictInt, Field(ge=0, le=24)]]

    @property
    def scenario_context(self) -> str:
        if self.workload_mode == "h24_plus_background":
            return "h24_origin_cohort_plus_background_and_attendance"
        return "historical_full_hour_workload_and_attendance"


class JointResult(Closed):
    context: str = "historical_full_hour_workload_and_attendance"
    historical_blocks: int = 0
    reasons: tuple[str, ...] = ()
    assessment: NetworkAssessment | None = None
    patient_workload: tuple[WardPatientWorkload, ...] = ()


def workload_context(snapshot: PublicSnapshot, skill: Skill) -> str:
    """Public stratum for total workload, independent of patient IDs and report receipt IDs.

    Preserve the multiset of care profiles, bed states, admission needs and their
    timing relative to origin. Keeping each patient's facts together distinguishes
    an anticipated discharge of a high-workload patient from that of another patient.
    """

    unordered = {
        "care",
        "tasks",
        "stays",
        "admissions",
        "beds",
        "obstacles",
        "requirements",
        "capabilities",
    }

    def relative(value: Any, field: str | None = None) -> Any:
        if isinstance(value, datetime):
            return (value - snapshot.as_of).total_seconds()
        if isinstance(value, (list, tuple)):
            items = [relative(x) for x in value]
            return sorted(items, key=canonical) if field in unordered else items
        if isinstance(value, dict):
            return {k: relative(v, k) for k, v in value.items()}
        return value

    bed_facts = {
        bed.bed_id: bed.model_dump(exclude={"bed_id", "provenance"}) for bed in snapshot.beds
    }
    stays = []
    for stay in snapshot.stays:
        facts = stay.model_dump(exclude={"stay_id", "bed_id", "provenance", "tasks"})
        facts["bed"] = bed_facts.get(stay.bed_id) if stay.bed_id else None
        facts["tasks"] = [task.model_dump(exclude={"task_id"}) for task in stay.tasks]
        stays.append(facts)
    payload = {
        "profile": [snapshot.unit.profile_id, snapshot.unit.profile_version],
        "beds": list(bed_facts.values()),
        "stays": stays,
        "admissions": [
            request.model_dump(exclude={"request_id", "provenance"})
            for request in snapshot.admissions
        ],
    }
    return f"{skill}:load1:{sha(relative(payload))}"


def background_workload_context(
    snapshot: PublicSnapshot, skill: Skill, *, exclude_future_batches: tuple[str, ...] = ()
) -> str:
    """Historical non-cohort stratum; hospital, unit and civil hour are indexed separately.

    At the historical origin the adapter counts NON-cohort demand independently.
    Match bed inventory/capabilities and initial census; modeled patient work, including
    the admission timing of named requests, enters only through H24.
    """
    payload = [
        snapshot.unit.profile_id,
        snapshot.unit.profile_version,
        sorted((b.status == "closed", tuple(sorted(b.capabilities))) for b in snapshot.beds),
        len(snapshot.stays),
        len(snapshot.admissions),
    ]
    if exclude_future_batches:
        # Historical labels in this stratum exclude both named and modeled arrival cohorts.
        return f"{skill}:background2:{sha([payload, sorted(set(exclude_future_batches))])}"
    return f"{skill}:background1:{sha(payload)}"


def _intersects(start: datetime, end: datetime, hour: datetime) -> bool:
    return start < hour + HOUR and hour < end


def _staff_grid(
    origin: NetworkOrigin,
    units: dict[str, PublicSnapshot],
    ledger: CommitmentState,
    skills: set[Skill],
    reasons: set[str],
    physical_cleanings: set[str],
) -> tuple[dict[WorkKey, int], dict[tuple[str, int], str], dict[str, dict[Skill, int]]]:
    """Remove named mobiles before drawing their attendance, retaining their origin status."""
    mobiles = {m.resource_id: m for m in origin.mobiles}
    stationary: dict[WorkKey, int] = {}
    contexts: dict[tuple[str, int], str] = {}
    reference = {uid: dict.fromkeys(skills, 0) for uid in units}
    for h in range(origin.hours):
        at = origin.as_of + h * HOUR
        assigned = {}
        registered = set()
        for uid, snap in units.items():
            for sk in skills:
                stationary[uid, sk, h] = 0
            for shift in snap.shifts:
                if not _intersects(shift.start, shift.end, at):
                    continue
                staff = shift.staff_id
                if not covers(shift.start, shift.end, at):
                    reasons.add(f"subhour_shift:{uid}:{staff}")
                    continue
                if staff in assigned:
                    reasons.add(f"overlapping_person:{staff}")
                assigned[staff] = (uid, shift.skill)
                if h == 0:
                    reference[uid][shift.skill] += 1
                mobile = mobiles.get(staff)
                if mobile is None:
                    stationary[uid, shift.skill, h] += 1
                elif (mobile.home_unit, mobile.skill) == (
                    uid,
                    shift.skill,
                ) and mobile.start_hour <= h < mobile.end_hour:
                    registered.add(staff)
                else:
                    reasons.add(f"mobile_home_or_shift_conflict:{staff}")

        claimed = set()
        for c in ledger.commitments:
            if (
                c.terminated()
                or at + HOUR <= c.effective_from
                or (c.effective_until and c.effective_until <= at)
            ):
                continue
            if c.kind == "cleaning" and c.effect_id in physical_cleanings:
                continue
            if c.kind != "reinforcement":
                # Aggregate workload observations cannot apply changes in bed, transfer
                # or discharge commitments to a patient-specific future trajectory.
                reasons.add(f"workload_commitment_unrepresented:{c.commitment_id}")
                continue
            assert c.effective_until is not None  # required by the staff allocation schema
            if not covers(c.effective_from, c.effective_until, at):
                reasons.add(f"subhour_reinforcement:{c.commitment_id}")
            if c.source_unit_id and c.source_unit_id != c.unit_id:
                reasons.add(f"inherited_loan_itinerary_unrepresented:{c.commitment_id}")
            names = set(c.staff_ids)
            if c.resource_id in mobiles:
                if names and c.resource_id not in names:
                    reasons.add(f"reinforcement_identity_conflict:{c.commitment_id}")
                names.add(c.resource_id)
            if c.realized and not c.staff_ids:
                reasons.add(f"present_staff_identities_missing:{c.commitment_id}")
            if max(c.requested, c.confirmed, c.realized) > len(names):
                reasons.add(f"unidentified_reinforcement:{c.commitment_id}")
            for name in names:
                if name in claimed:
                    reasons.add(f"overlapping_reinforcement:{name}")
                claimed.add(name)
                m = mobiles.get(name)
                if m is None:
                    if name not in c.staff_ids or assigned.get(name) != (c.unit_id, c.skill):
                        reasons.add(f"unrepresented_reinforcement:{c.commitment_id}")
                    continue
                if (c.unit_id, c.skill) != (
                    m.home_unit,
                    m.skill,
                ) or not m.start_hour <= h < m.end_hour:
                    reasons.add(f"mobile_home_or_shift_conflict:{name}")
                if name in c.staff_ids and assigned.get(name) != (c.unit_id, c.skill):
                    reasons.add(f"projected_presence_missing:{name}")
                registered.add(name)
                status = (
                    "present"
                    if name in c.staff_ids
                    else ("confirmed" if c.confirmed else "requested")
                )
                contexts[name, h] = f"{name}:{status}"
        for m in origin.mobiles:
            if m.start_hour <= h < m.end_hour:
                if m.resource_id not in registered:
                    reasons.add(f"mobile_slot_not_in_shared_origin:{m.resource_id}")
                contexts.setdefault((m.resource_id, h), m.resource_id)
    return stationary, contexts, reference


def _history(
    records: Iterable[EventRecord],
    hospital_id: str,
    contexts: dict[tuple[str, str], set[str]],
    cutoff: datetime,
) -> tuple[dict[HistoricalKey, EventRecord], set[HistoricalKey]]:
    # Resolve all versions of a potentially useful identity before indexing a
    # slot: a correction may change its context, date, or withdraw its label.
    versions: dict[tuple[str, str, str], list[EventRecord]] = defaultdict(list)
    for row in records:
        if (
            row.hospital_id == hospital_id
            and row.available_at <= cutoff
            and (row.unit_id, row.target) in contexts
        ):
            versions[row.unit_id, row.target, row.sample_id].append(row)
    history: dict[HistoricalKey, EventRecord] = {}
    ambiguous = set()
    for (uid, target, _), rows in versions.items():
        wanted = contexts[uid, target]
        if not any(row.context in wanted for row in rows):
            continue
        for row in visible_records(rows, as_of=cutoff):
            if row.context not in wanted:
                continue
            key = (uid, target, row.context, row.start, row.background_origin)
            if key in history:
                ambiguous.add(key)
            history[key] = row
    return history, ambiguous


def _scenario(
    start: datetime,
    origin: NetworkOrigin,
    stationary: dict[WorkKey, int],
    work: dict[tuple[str, Skill], str],
    attendance: dict[tuple[str, int], str],
    travel: dict[str, int],
    history: dict[HistoricalKey, EventRecord],
    ambiguous: set[HistoricalKey],
    skipped: set[str],
    composed: bool,
) -> NetworkScenario | None:
    cells = []
    for (uid, skill, h), staff in stationary.items():
        target = "background_workload" if composed else "workload"
        key = (uid, target, work[uid, skill], start + h * HOUR, start if composed else None)
        row = history.get(key)
        if key in ambiguous:
            skipped.add("ambiguous_hourly_measurements")
            return None
        if row is None:
            return None
        if row.context_available_at is None or row.context_available_at > start:
            skipped.add("context_unavailable_at_historical_origin")
            return None
        if row.value is None or not row.value.is_integer():
            skipped.add("fractional_staff_minutes_unsupported")
            return None
        cells.append(
            CoverageCell(
                unit_id=uid,
                skill=skill,
                hour=h,
                base_minutes=int(row.value),
                stationary_staff=staff,
            )
        )
    states = []
    for m in origin.mobiles:
        flags = [False] * origin.hours
        for h in range(m.start_hour, m.end_hour):
            context = attendance[m.resource_id, h]
            key = (m.home_unit, "reinforcement", context, start + h * HOUR, None)
            row = history.get(key)
            if key in ambiguous:
                skipped.add("ambiguous_hourly_measurements")
                return None
            if row is None:
                return None
            if row.context_available_at is None or row.context_available_at > start:
                skipped.add("context_unavailable_at_historical_origin")
                return None
            flags[h] = bool(row.value)
        states.append(
            MobileRealization(
                resource_id=m.resource_id,
                present_hours=tuple(flags),
                travel_hours=travel[m.resource_id],
            )
        )
    return NetworkScenario(
        scenario_id=f"history:{int(start.timestamp())}",
        weight=1.0,
        cells=tuple(cells),
        mobile_states=tuple(states),
    )


def _apply_native_limits(
    assessment: NetworkAssessment,
    origin: NetworkOrigin,
    plans: tuple[StaffingPlan, ...],
    units: dict[str, PublicSnapshot],
    travel: dict[str, int],
) -> NetworkAssessment:
    """Apply the same cumulative native lender cap across all recipients of a loan."""
    capacities = lender_capacities(
        [offer for snap in units.values() for offer in snap.reinforcements]
    )
    scopes = {unit.unit_id: unit for unit in origin.units}
    mobiles = {m.resource_id: m for m in origin.mobiles}
    impacts = [assessment.plans[0]]
    for plan, impact in zip(plans, assessment.plans[1:], strict=True):
        # The donor still loses the person while they travel back. Overlapping
        # return reservations for the same identity consume just one place.
        booked = {
            (move.resource_id, h)
            for move in plan.moves
            for h in range(
                move.start_hour,
                min(mobiles[move.resource_id].end_hour, move.end_hour + travel[move.resource_id]),
            )
        }
        loans = Counter(
            (mobiles[person].home_unit, mobiles[person].skill, h) for person, h in booked
        )
        problems = []
        for (uid, skill, h), count in sorted(loans.items()):
            cap = capacities.get((uid, skill, origin.as_of + h * HOUR))
            if cap is None:
                continue
            key = f"{uid}:{skill}:{h}"
            floor = scopes[uid].minimum_staff.get(skill)
            if cap.spare is None:
                problems.append(f"native_lender_commitment_unknown:{key}")
            elif cap.minimum is None or floor is None or floor[h] < cap.minimum:
                problems.append(f"native_lender_floor_understated:{key}")
            elif count > cap.spare:
                problems.append(f"native_lender_spare_exceeded:{key}")
        impacts.append(
            impact.model_copy(
                update={
                    "admissible": impact.admissible and not problems,
                    "native_lending_violations": tuple(problems),
                }
            )
        )
    return assessment.model_copy(
        update={"selected_plan_id": select_staffing_plan(impacts), "plans": tuple(impacts)}
    )


def joint_assessment(
    options: StaffingOptions,
    snapshots: tuple[PublicSnapshot, ...],
    ledger: CommitmentState,
    records: Iterable[EventRecord],
    min_samples: int,
    *,
    profile: dict[str, Any] | None = None,
    cleaning_bindings: tuple[CleaningBinding, ...] = (),
    admission_guard: AdmissionGuard | None = None,
    placement: Mapping[str, WardPlacementPolicy] | None = None,
) -> JointResult:
    if not 1 <= min_samples <= 64:
        raise ValueError("Aligned empirical history requires 1..64 complete blocks")
    composed = options.workload_mode == "h24_plus_background"
    context = options.scenario_context
    origin = options.origin
    if composed and admission_guard is None:
        return JointResult(context=context, reasons=("shared_admission_bounds_required",))
    if admission_guard is not None and (
        admission_guard.state.at != origin.as_of
        or admission_guard.state.hospital_id != ledger.hospital_id
    ):
        raise ValueError("Admission bounds differ from the shared hospital or origin")
    units = {w.unit.unit_id: w for w in snapshots}
    mobile_ids = {m.resource_id for m in origin.mobiles}
    if not mobile_ids or set(options.travel_hours) != mobile_ids:
        raise ValueError("Declare every mobile and its reallocation delay")
    if (
        len(units) != len(snapshots)
        or {u.unit_id for u in origin.units} != units.keys()
        or origin.as_of != ledger.as_of
        or any(s.as_of != origin.as_of for s in snapshots)
    ):
        raise ValueError("Network scope or forecast origin differs from native units")
    if any(
        c.hospital_id != ledger.hospital_id
        or c.unit_id not in units
        or c.available_at > origin.as_of
        for c in ledger.commitments
    ):
        raise ValueError("Commitment outside the observable network origin")
    skills = {m.skill for m in origin.mobiles}
    for u in origin.units:
        skills.update(u.minimum_staff)
        skills.update(u.reference_staff)
    for s in snapshots:
        skills.update(shift.skill for shift in s.shifts)
        skills.update(window.skill for window in s.roster_coverage)
        skills.update(offer.skill for offer in s.reinforcements)
        for request in s.admissions:
            skills.update(p.skill for p in request.care)
        for stay in s.stays:
            skills.update(p.skill for p in stay.care)
            skills.update(t.skill for t in stay.tasks)
    skills.update(c.skill for c in ledger.commitments if c.skill)
    reasons: set[str] = set()
    for uid, s in units.items():
        reasons.update(f"snapshot_issue:{uid}:{issue}" for issue in s.issues)
        for sk in skills:
            if not all(roster_known(s, sk, origin.as_of, origin.hours)):
                reasons.add(f"incomplete_roster:{uid}:{sk}")
        for stay in s.stays:
            for task in stay.tasks:
                if (
                    task.staff_required > 1
                    and origin.as_of <= task.start < origin.as_of + origin.hours * HOUR
                ):
                    reasons.add(f"simultaneous_task_not_identified_in_aggregate:{uid}:{task.skill}")
    physical_cleanings = set()
    if composed:
        # A missing care intensity cannot be distinguished from true zero by H24.
        for uid, snap in units.items():
            profiles = [(s.stay_id, s.care) for s in snap.stays] + [
                (a.request_id, a.care) for a in snap.admissions
            ]
            for person, care in profiles:
                if Counter(c.skill for c in care) != {"IDE": 1, "AS": 1}:
                    reasons.add(f"cohort_care_profile_incomplete_or_ambiguous:{uid}:{person}")
        bindings = {b.effect_id: b for b in cleaning_bindings if b.source != "native_unchanged"}
        for c in ledger.commitments:
            if c.kind != "cleaning" or not c.applies_at(origin.as_of) or c.effect_state != "active":
                continue
            b = bindings.get(c.effect_id)
            bed = next((bed for bed in units[c.unit_id].beds if bed.bed_id == c.resource_id), None)
            if (
                b
                and (b.commitment_id, b.unit_id, b.bed_id, b.started_at)
                == (c.commitment_id, c.unit_id, c.resource_id, c.started_at)
                and bed
                and bed.status == "cleaning"
                and bed.cleaning is not None
                and bed.cleaning == b.native_hours
            ):
                physical_cleanings.add(c.effect_id)
        resolved_beds = {
            (b.unit_id, b.bed_id) for b in cleaning_bindings if b.effect_id in physical_cleanings
        }
        for uid, snap in units.items():
            reasons.update(
                f"cleaning_not_bound_to_shared_effect:{uid}:{bed.bed_id}"
                for bed in snap.beds
                if bed.status == "cleaning" and (uid, bed.bed_id) not in resolved_beds
            )
    stationary, attendance, reference = _staff_grid(
        origin, units, ledger, skills, reasons, physical_cleanings
    )
    owner: dict[str, str] = {}
    for (person, _), label in attendance.items():
        if label == "all" or len(label) > 160 or owner.setdefault(label, person) != person:
            reasons.add(f"ambiguous_mobile_attendance_context:{person}")
    scopes = []
    for u in origin.units:
        if u.reference_beds != len(units[u.unit_id].beds):
            raise ValueError("Reference scale must equal the physical bed inventory at origin")
        if any(reference[u.unit_id][sk] != value for sk, value in u.reference_staff.items()):
            reasons.add(f"reference_staff_differs_from_origin_roster:{u.unit_id}")
        scopes.append(u.model_copy(update={"reference_staff": reference[u.unit_id]}))
    if reasons:
        return JointResult(context=context, reasons=tuple(sorted(reasons)))
    origin = origin.model_copy(update={"units": tuple(scopes)})
    workload_target = "background_workload" if composed else "workload"
    work = {
        (uid, skill): (
            background_workload_context(
                snap,
                skill,
                exclude_future_batches=tuple(b.id for b in placement[uid].batches)
                if placement and uid in placement
                else (),
            )
            if composed
            else workload_context(snap, skill)
        )
        for uid, snap in units.items()
        for skill in skills
    }
    contexts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (uid, _), ctx in work.items():
        contexts[uid, workload_target].add(ctx)
    for m in origin.mobiles:
        contexts[m.home_unit, "reinforcement"].update(
            attendance[m.resource_id, h] for h in range(m.start_hour, m.end_hour)
        )
    history, ambiguous = _history(records, ledger.hospital_id, contexts, origin.as_of)
    local_hours = [(origin.as_of + h * HOUR).astimezone(PARIS).hour for h in range(origin.hours)]
    starts = {
        at
        for _, target, _, at, cut in history
        if target == workload_target
        and (not composed or at == cut)
        and at.astimezone(PARIS).hour == local_hours[0]
    }
    scenarios = []
    for start in sorted(starts, reverse=True):
        if start + origin.hours * HOUR > origin.as_of or any(
            (start + h * HOUR).astimezone(PARIS).hour != hour for h, hour in enumerate(local_hours)
        ):
            continue
        draw = _scenario(
            start,
            origin,
            stationary,
            work,
            attendance,
            options.travel_hours,
            history,
            ambiguous,
            reasons,
            composed,
        )
        if draw is not None:
            scenarios.append(draw)
            if len(scenarios) == 64:
                break
    historical_blocks = len(scenarios)
    if historical_blocks < min_samples:
        reasons.add("insufficient_aligned_history")
        # A block needs both workload and attendance. Attribute a missing stream
        # only when its required context is absent from the visible history.
        observed_contexts = {(uid, target, ctx) for uid, target, ctx, _, _ in history}
        reasons.update(
            f"conditioned_workload_history_required:{uid}:{skill}"
            for (uid, skill), ctx in work.items()
            if ctx != skill and (uid, workload_target, ctx) not in observed_contexts
        )
        for mobile in origin.mobiles:
            if any(
                (mobile.home_unit, "reinforcement", attendance[mobile.resource_id, h])
                not in observed_contexts
                for h in range(mobile.start_hour, mobile.end_hour)
            ):
                reasons.add(f"mobile_attendance_history_required:{mobile.resource_id}")
        return JointResult(
            context=context, historical_blocks=historical_blocks, reasons=tuple(sorted(reasons))
        )
    patient_workload: tuple[WardPatientWorkload, ...] = ()
    if composed:
        native, patient_workload, problems = native_workload(
            units,
            profile if profile is not None else load_profile(),
            origin.hours,
            admission_guard,
            placement,
        )
        if problems:
            return JointResult(
                context=context, historical_blocks=historical_blocks, reasons=problems
            )
        scenarios = combine_with_background(scenarios, native, patient_workload[0].native_seeds)
    result = assess_network(origin, scenarios, options.plans)
    return JointResult(
        context=context,
        patient_workload=patient_workload,
        historical_blocks=historical_blocks,
        reasons=tuple(sorted(reasons)),
        assessment=_apply_native_limits(result, origin, options.plans, units, options.travel_hours),
    )
