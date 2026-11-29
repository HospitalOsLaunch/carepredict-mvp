"""Research-only comparison of native no-op trajectories at a shared public origin."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import Field, StrictInt

from hospitalos.decision_support.candidates import make_plan
from hospitalos.decision_support.contracts import Observation, PlanMetrics, PublicSnapshot
from hospitalos.decision_support.reference_forecaster import ForecastConfig
from hospitalos.decision_support.resources import hour_index, roster_known
from hospitalos.decision_support.snapshot import build_snapshot, load_profile, sha
from hospitalos.hybrid.models import Action, State
from hospitalos.hybrid.planning import Candidate, PlanRequest, evaluate
from hospitalos.hybrid.preparation import validate_preparation
from hospitalos.hybrid.scenarios import FutureAssumptions

from .admission_guard import AdmissionGuard
from .cleaning_bridge import CleaningBinding, apply_cleaning_forecasts
from .commitments import (
    CommitmentRevision,
    CommitmentState,
    EngineProjection,
    ProjectionLimit,
    project_network_commitments,
    replay_commitments,
)
from .contract import Closed, Identifier, instant
from .event_forecasts import EventDistribution, EventForecastModel, EventRecord, Target
from .joint_history import JointResult, StaffingOptions, joint_assessment
from .placement import (
    PlacementOptions,
    PlacementSummary,
    WardPlacementPolicy,
    placement_policies,
    placement_summary,
)
from .placement_forecast import WardForecaster


class WardInput(Closed):
    hospital_id: Identifier
    unit_id: Identifier
    observations: Annotated[tuple[Observation, ...], Field(max_length=2000)]


class EventQuery(Closed):
    unit_id: Identifier
    target: Target
    at: datetime | None = None
    effect_id: Identifier | None = None
    context: Identifier = "all"
    context_available_at: datetime | None = None


class DynamicsRequest(Closed):
    hybrid: PlanRequest
    wards: Annotated[tuple[WardInput, ...], Field(min_length=1, max_length=32)]
    commitments: Annotated[tuple[CommitmentRevision, ...], Field(max_length=5000)] = ()
    history: Annotated[tuple[EventRecord, ...], Field(max_length=100000)] = ()
    queries: Annotated[tuple[EventQuery, ...], Field(max_length=160)] = ()
    min_samples: Annotated[StrictInt, Field(ge=2, le=64)] = 3
    staffing: StaffingOptions | None = None
    placement: PlacementOptions | None = None


class ForecastAnswer(Closed):
    query: EventQuery
    distribution: EventDistribution


class WardBaseline(Closed):
    basis: Literal["habitual_practice_under_nominal_roster"] = (
        "habitual_practice_under_nominal_roster"
    )
    unit_id: str
    snapshot_id: str
    reasons: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    metrics: PlanMetrics | None = None
    placement: tuple[PlacementSummary, ...] = ()


class DynamicsResult(Closed):
    status: Literal["synthetic_shadow"] = "synthetic_shadow"
    ledger: CommitmentState
    origin_fingerprint: str
    hybrid_fingerprint: str
    cleaning_bindings: tuple[CleaningBinding, ...]
    hybrid_reasons: tuple[str, ...]
    hybrid_no_op: Candidate | None
    staffing_no_op: tuple[WardBaseline, ...]
    projection_limits: tuple[ProjectionLimit, ...]
    forecasts: tuple[ForecastAnswer, ...]
    network: JointResult | None


def _cross_check(
    state: State, snapshots: tuple[PublicSnapshot, ...], hours: int
) -> tuple[str, ...]:
    wards = {w.unit.unit_id for w in snapshots}
    if wards != {u.id for u in state.units} or len(wards) != len(snapshots):
        raise ValueError("Both engines require the same unique unit roster")
    beds = {b.id: b for b in state.beds}
    occupants = Counter((b.unit_id, b.id, b.occupant) for b in state.beds if b.occupant)
    claims = Counter((w.unit.unit_id, s.bed_id, s.stay_id) for w in snapshots for s in w.stays)
    if claims != occupants:
        raise ValueError("Occupied bed or stay identity differs between engines")
    patients = {p.id: p for p in state.patients}
    queue = {p.id for p in state.patients if p.status == "waiting"}
    seen: set[str] = set()
    admission_ids: set[str] = set()
    future_admissions: list[str] = []
    for w in snapshots:
        uid = w.unit.unit_id
        expected = {b.id for b in state.beds if b.unit_id == uid}
        if expected != {b.bed_id for b in w.beds}:
            raise ValueError(f"Bed inventory differs for {uid}")
        for b in w.beds:
            other = beds[b.bed_id]
            if set(other.capabilities) != set(b.capabilities) or other.state != (
                "dirty" if b.status == "cleaning" else b.status
            ):
                raise ValueError(f"Conflicting physical bed observation: {b.bed_id}")
        for stay in w.stays:
            patient = patients.get(stay.stay_id)
            if (
                patient
                and patient.medically_cleared is not None
                and stay.medical_authorization != "unknown"
                and patient.medically_cleared != (stay.medical_authorization == "authorized")
            ):
                raise ValueError(f"Conflicting discharge authorization: {stay.stay_id}")
        for admission in w.admissions:
            rid = admission.request_id
            if rid in admission_ids:
                raise ValueError(f"Duplicate receiving unit for admission: {rid}")
            admission_ids.add(rid)
            offset = (admission.expected_arrival - state.at) / timedelta(hours=1)
            nominal = max(0, hour_index(state.at, admission.expected_arrival))
            first = nominal + min(admission.arrival_delay.support)
            last = nominal + max(admission.arrival_delay.support)
            if 0 < offset < hours and not offset.is_integer() and first < hours:
                raise ValueError(f"Subhour arrival cannot be faithfully timed by H24: {rid}")
            if first > 0:
                if rid in patients:
                    raise ValueError(f"Future admission conflicts with a known patient: {rid}")
                if first < hours:
                    future_admissions.append(rid)
                continue
            if last > 0 or admission.expected_arrival > state.at:
                raise ValueError(f"Hourly arrival cannot establish the current queue: {rid}")
            p = patients.get(admission.request_id)
            if (
                not p
                or p.id not in queue
                or p.id in seen
                or uid not in p.compatible_units
                or set(admission.requirements) != set(p.requirements)
            ):
                raise ValueError(f"Unreconciled current admission: {admission.request_id}")
            seen.add(p.id)
    if seen != queue:
        raise ValueError("Current waiting identities differ between engines")
    return tuple(sorted(future_admissions))


def _visible_native_commitments(
    state: State, snapshots: tuple[PublicSnapshot, ...], ledger: CommitmentState
) -> None:
    """A native booking without its effective identity cannot initialize both engines."""
    rows = ledger.commitments
    for bed in state.beds:
        if bed.reserved_for and not any(
            r.kind == "bed_reservation"
            and r.unit_id == bed.unit_id
            and r.resource_id == bed.id
            and r.subject_id == bed.reserved_for
            and r.applies_at(ledger.as_of)
            and (r.confirmed or r.effect_state == "active")
            for r in rows
        ):
            raise ValueError(f"Missing shared reservation for {bed.id}")
    locations = {b.occupant: b.unit_id for b in state.beds if b.occupant}
    for d in state.discharges:
        if d.transport_requested and not any(
            r.kind == "transport"
            and r.subject_id == d.id
            and r.resource_id == d.transport_pool_id
            and (r.source_unit_id or r.unit_id) == locations.get(d.id)
            and not r.terminated()
            and (r.effective_until is None or ledger.as_of < r.effective_until)
            for r in rows
        ):
            raise ValueError(f"Missing shared transport for {d.id}")
    for w in snapshots:
        for stay in w.stays:
            if stay.planned_departure and not any(
                r.unit_id == w.unit.unit_id
                and r.kind == "planned_departure"
                and r.subject_id == stay.stay_id
                and not r.terminated()
                and (r.confirmed or r.effect_state == "active")
                and r.effective_from == stay.planned_departure
                for r in rows
            ):
                raise ValueError(f"Missing shared departure for {stay.stay_id}")
        for b in w.beds:
            if b.status == "cleaning" and not any(
                r.unit_id == w.unit.unit_id
                and r.kind == "cleaning"
                and r.resource_id == b.bed_id
                and r.applies_at(ledger.as_of)
                and r.effect_state == "active"
                and r.started_at is not None
                for r in rows
            ):
                raise ValueError(f"Missing shared cleaning for {b.bed_id}")


def _predict(model: EventForecastModel, ledger: CommitmentState, q: EventQuery) -> ForecastAnswer:
    started = None
    if q.target in ("transport", "cleaning"):
        row = next((r for r in ledger.commitments if r.effect_id == q.effect_id), None)
        if row is None or row.kind != q.target or row.unit_id != q.unit_id:
            raise ValueError("A duration query must identify the matching shared effect")
        if (
            row.terminated()
            or (row.status in ("completed", "failed", "cancelled") and row.effect_state != "active")
            or (row.effective_until is not None and row.effective_until <= ledger.as_of)
        ):
            raise ValueError("A residual distribution requires an ongoing episode")
        started = row.requested_at if q.target == "transport" else row.started_at
        if q.target == "cleaning" and row.effect_state != "active":
            raise ValueError("Cleaning has no observed active effect")
        if started is None:
            raise ValueError("The actual cleaning start is unknown")
    elif q.effect_id is not None:
        raise ValueError("Only duration queries bind a clock to a shared effect")
    dist = model.predict(
        q.target,
        q.unit_id,
        as_of=ledger.as_of,
        at=q.at,
        started_at=started,
        context=q.context,
        context_available_at=q.context_available_at,
        hospital_id=ledger.hospital_id,
    )
    return ForecastAnswer(query=q, distribution=dist)


def _hybrid_baseline(
    req: PlanRequest, p: EngineProjection, extra: tuple[str, ...]
) -> tuple[Candidate | None, tuple[str, ...]]:
    reasons = (
        *extra,
        *p.hybrid.issues,
        *(x.code for x in p.unsupported if x.blocking and x.engine == "hybrid"),
    )
    if reasons:
        return None, tuple(sorted(set(reasons)))
    if req.preparation:
        validate_preparation(p.hybrid, req.preparation)
    if p.hybrid_changes:
        original = req.future or FutureAssumptions(declared_at=req.at)
        changes = list(original.changes)
        changes.extend(c for c in p.hybrid_changes if c not in changes)
        future = FutureAssumptions(
            declared_at=original.declared_at, arrivals=original.arrivals, changes=tuple(changes)
        )
        req = req.model_copy(update={"future": future})
    res = evaluate(p.hybrid, Action(kind="no_op"), req).candidate
    return (None, res.violations) if res.violations else (res, ())


def _ward_baseline(
    snap: PublicSnapshot,
    profile: dict[str, Any],
    hours: int,
    limits: tuple[str, ...],
    guard: AdmissionGuard,
    placement: WardPlacementPolicy | None = None,
) -> WardBaseline:
    missing = tuple(
        f"incomplete_roster:{sk}"
        for sk in ("IDE", "AS")
        if not all(roster_known(snap, sk, snap.as_of, hours))
    )
    reasons = tuple(sorted({*limits, *snap.issues, *missing}))
    result = WardBaseline(unit_id=snap.unit.unit_id, snapshot_id=snap.snapshot_id, reasons=reasons)
    if reasons:
        return result
    cfg = ForecastConfig(
        profile,
        None,
        tuple(profile["forecast"]["selection_seeds"]),
        snap.as_of,
        hours,
    )
    forecaster = WardForecaster(placement)
    baseline = make_plan(snap, "auto", (), "Pratique habituelle")
    runs = forecaster.runs(snap, baseline, cfg)
    guard_reasons = guard.reasons(snap, runs)
    if guard_reasons:
        return result.model_copy(update={"reasons": guard_reasons})
    reference = forecaster.forecast(snap, baseline, cfg)
    return result.model_copy(
        update={
            "warnings": reference.warnings,
            "reasons": reference.violations,
            "metrics": reference.metrics if reference.admissible else None,
            "placement": placement_summary(snap, runs)
            if placement and reference.admissible
            else (),
        }
    )


def _placement_covered_reservations(
    p: EngineProjection, policies: dict[str, WardPlacementPolicy], end: datetime
) -> set[str]:
    # A reservation made earlier may already be in transit at the origin. Applying
    # the full dispatch law again would reset its clock, so only handle fresh ones.
    at = p.ledger.as_of
    beds = {b.id: b for b in p.hybrid.beds}
    conflicts = {
        limit.effect_id
        for limit in p.unsupported
        if limit.engine == "hybrid"
        and limit.blocking
        and limit.code != "reservation_expiry_requires_refresh"
    }
    return {
        row.effect_id
        for row in p.ledger.commitments
        if row.kind == "bed_reservation"
        and row.unit_id in policies
        and row.effect_id not in conflicts
        and row.applies_at(at)
        and (row.effective_until is None or row.effective_until >= end)
        and row.effective_from == at
        and (row.started_at is None or row.started_at == at)
        and (row.status != "in_progress" or row.started_at == at)
        and row.resource_id in beds
        and beds[row.resource_id].reserved_for == row.subject_id
    }


def _snapshot(w: WardInput, at: datetime, profile: dict[str, Any]) -> PublicSnapshot:
    visible: dict[str, Observation] = {}
    for o in w.observations:
        if o.available_at > at:
            continue
        old = visible.get(o.obs_id)
        if old is not None and old.model_dump(exclude={"available_at"}) != o.model_dump(
            exclude={"available_at"}
        ):
            raise ValueError(f"Conflicting ward observation identity: {o.obs_id}")
        if old is None or o.available_at < old.available_at:
            visible[o.obs_id] = o
    try:
        return build_snapshot(visible.values(), at, {**profile, "unit_id": w.unit_id})
    except (KeyError, TypeError) as error:
        raise ValueError(f"Malformed native observation for {w.unit_id}: {error}") from error


def assess_dynamics(request: DynamicsRequest) -> DynamicsResult:
    req = request.hybrid
    if req.horizon_minutes % 60 or req.at.minute or req.at.second or req.at.microsecond:
        raise ValueError("The shared native comparison requires whole-hour origins and horizons")
    if any(w.hospital_id != req.hospital_id for w in request.wards):
        raise ValueError("Ward feed belongs to a different hospital")
    profile = load_profile()
    state = req.state()
    snapshots = tuple(_snapshot(w, req.at, profile) for w in request.wards)
    hours = req.horizon_minutes // 60
    future_admissions = _cross_check(state, snapshots, hours)
    ledger = replay_commitments(request.commitments, req.hospital_id, req.at)
    origin_id = sha(
        [
            ledger.fingerprint,
            state.fingerprint,
            sorted((s.unit.unit_id, s.fingerprint) for s in snapshots),
        ]
    )
    p = project_network_commitments(ledger, state, snapshots)
    _visible_native_commitments(p.hybrid, p.staffing, ledger)
    units = {s.unit.unit_id for s in snapshots}
    if any(q.unit_id not in units for q in request.queries):
        raise ValueError("Forecast query outside the shared unit roster")
    relevant = (
        r for r in request.history if r.hospital_id == req.hospital_id and r.unit_id in units
    )
    model = EventForecastModel.fit(relevant, as_of=req.at, min_samples=request.min_samples)
    if any(
        q.at is not None
        and not req.at <= instant(q.at) < req.at + timedelta(minutes=req.horizon_minutes)
        for q in request.queries
    ):
        raise ValueError("Forecast query lies outside the requested native horizon")
    p, cleaning_bindings = apply_cleaning_forecasts(p, model)
    forecasts = tuple(_predict(model, ledger, q) for q in request.queries)
    # The native hybrid future encodes aggregate sampled arrivals, without the
    # identity of a known future ward request. It cannot inherit that request.
    extra = tuple(
        f"future_ward_admission_requires_shared_identity:{rid}" for rid in future_admissions
    )
    guard = AdmissionGuard(state=p.hybrid, future=req.future, inherited_changes=p.hybrid_changes)
    policies = (
        placement_policies(request.placement, guard, p.staffing, hours=hours)
        if request.placement
        else {}
    )
    placement_in_horizon = bool(policies) and bool(
        any(
            max(0, hour_index(s.as_of, r.expected_arrival)) + min(r.arrival_delay.support) < hours
            for s in p.staffing
            if s.unit.unit_id in policies
            for r in s.admissions
        )
        or (
            req.future
            and any(
                set(b.compatible_units).intersection(policies)
                and max(b.count_options) > 0
                and min(b.minute_options) < req.horizon_minutes
                for b in req.future.arrivals
            )
        )
    )
    if placement_in_horizon:
        extra += ("placement_delay_not_represented_in_minute_engine",)
    covered = _placement_covered_reservations(p, policies, req.at + timedelta(hours=hours))
    limits = tuple(
        x
        for x in p.unsupported
        if not (
            x.engine == "staffing"
            and x.code == "bed_reservation_unrepresentable"
            and x.effect_id in covered
        )
    )
    bed, bed_reasons = _hybrid_baseline(req, p, extra)
    effects = {r.effect_id: r for r in ledger.commitments}

    def impacts(limit: ProjectionLimit, uid: str) -> bool:
        r = effects[limit.effect_id]
        return uid in (r.unit_id, r.source_unit_id)

    wards = tuple(
        _ward_baseline(
            s,
            profile,
            hours,
            tuple(
                x.code
                for x in limits
                if x.engine == "staffing" and x.blocking and impacts(x, s.unit.unit_id)
            ),
            guard,
            policies.get(s.unit.unit_id),
        )
        for s in p.staffing
    )
    network = None
    if request.staffing:
        if (
            request.staffing.origin.as_of != req.at
            or {u.unit_id for u in request.staffing.origin.units} != units
        ):
            raise ValueError("Network and native comparison origins or units differ")
        if request.staffing.origin.hours != hours:
            raise ValueError("Network and native comparison horizons differ")
        blockers = {*state.issues, *(reason for w in wards for reason in w.reasons)}
        if placement_in_horizon and request.staffing.workload_mode == "historical_total":
            blockers.add("placement_requires_h24_plus_background")
        network = (
            JointResult(context=request.staffing.scenario_context, reasons=tuple(sorted(blockers)))
            if blockers
            else joint_assessment(
                request.staffing,
                p.staffing,
                ledger,
                model.records,
                request.min_samples,
                profile=profile,
                cleaning_bindings=cleaning_bindings,
                admission_guard=guard,
                placement=policies,
            )
        )
    return DynamicsResult(
        ledger=ledger,
        cleaning_bindings=cleaning_bindings,
        origin_fingerprint=origin_id,
        hybrid_fingerprint=p.hybrid.fingerprint,
        hybrid_reasons=bed_reasons,
        hybrid_no_op=bed,
        staffing_no_op=wards,
        projection_limits=limits,
        forecasts=forecasts,
        network=network,
    )
