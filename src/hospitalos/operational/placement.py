"""Hourly patient placement after a clean, compatible bed and movement slot are available."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from functools import cached_property
from statistics import mean
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import Field, StrictInt, field_validator, model_validator

from hospitalos.decision_support.contracts import (
    AdmissionRequest,
    CareProfile,
    Distribution,
    Provenance,
    PublicSnapshot,
)
from hospitalos.decision_support.resources import hour_index_ceil
from hospitalos.hybrid.innovations import uniform
from hospitalos.hybrid.models import Patient, compatible
from hospitalos.hybrid.scenarios import (
    ArrivalBatch,
    BedAdmissions,
    FutureArrival,
    FutureAssumptions,
    ResourceChange,
    sample_future,
)

from .contract import Closed, Identifier, instant

if TYPE_CHECKING:
    from hospitalos.decision_support.reference_forecaster import Run, SampledProvider

    from .admission_guard import AdmissionGuard


class PlacementDelay(Closed):
    """Finite public law in minutes; accepts empirical counts or positive probability mass."""

    support: Annotated[
        tuple[Annotated[StrictInt, Field(ge=0)], ...], Field(min_length=1, max_length=1441)
    ]
    weights: Annotated[
        tuple[Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)], ...],
        Field(min_length=1, max_length=1441),
    ]

    valid_horizon_minutes: Annotated[StrictInt, Field(ge=1)] | None = Field(
        default=None,
        description="Maximum identifiable horizon for a restricted law with an unresolved tail.",
    )

    @model_validator(mode="after")
    def shape(self) -> Self:
        if len(self.support) != len(self.weights) or len(set(self.support)) != len(self.support):
            raise ValueError("Each distinct placement duration requires one positive weight")
        return self

    @cached_property
    def _quantiles(self) -> tuple[tuple[int, ...], tuple[Fraction, ...]]:
        # Canonical inverse CDF; equivalent laws share exactly the same draws.
        pairs = sorted(zip(self.support, self.weights, strict=True))
        cumulative = Fraction(0)
        totals = []
        for _, weight in pairs:
            cumulative += Fraction(str(weight))
            totals.append(cumulative)
        return tuple(t for t, _ in pairs), tuple(t / cumulative for t in totals)

    def sample(self, seed: int, person: str) -> int:
        minutes, quantiles = self._quantiles
        draw = uniform(seed, 0, "patient_placement_minutes", person)
        return minutes[bisect_right(quantiles, Fraction(draw))]


class WardPlacement(Closed):
    unit_id: Identifier
    # Finite distribution in minutes from dispatch to physical installation.
    delay_minutes: PlacementDelay
    parallel_slots: Annotated[StrictInt, Field(ge=0, le=1000)]
    transport_pool_id: Identifier | None = None


class FutureCare(Closed):
    batch_id: Identifier
    care: tuple[CareProfile, ...]
    admission_task_minutes: Annotated[StrictInt, Field(ge=0)]

    @model_validator(mode="after")
    def unambiguous(self) -> Self:
        if Counter(c.skill for c in self.care) != {"IDE": 1, "AS": 1}:
            raise ValueError("Future care requires one explicit profile for each skill")
        return self


class PlacementOptions(Closed):
    available_at: datetime
    source: Identifier
    wards: Annotated[tuple[WardPlacement, ...], Field(min_length=1, max_length=32)]
    future_care: Annotated[tuple[FutureCare, ...], Field(max_length=32)] = ()
    future_priorities: dict[Identifier, Annotated[StrictInt, Field(ge=1, le=5)]] = {}

    @field_validator("available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class PlacementSummary(Closed):
    request_id: str
    expected_capped_admission_hour: float
    probability_admitted_by_last_grid_point: float = Field(
        description="Probability of installation by h=H-1 on the hourly grid (180 min for H4)."
    )
    admission_cdf: tuple[float, ...]


def placement_summary(
    snapshot: PublicSnapshot, runs: Sequence[Run]
) -> tuple[PlacementSummary, ...]:
    hours = runs[0].hours
    summaries = []
    for request in sorted(snapshot.admissions, key=lambda r: r.request_id):
        times = [r.admissions.get(request.request_id, hours) for r in runs]
        cdf = tuple(mean(t <= h for t in times) for h in range(hours))
        summaries.append(
            PlacementSummary(
                request_id=request.request_id,
                expected_capped_admission_hour=mean(times),
                probability_admitted_by_last_grid_point=cdf[-1],
                admission_cdf=cdf,
            )
        )
    return tuple(summaries)


@dataclass(frozen=True)
class WardPlacementPolicy:
    profile: WardPlacement
    options: PlacementOptions
    guard: AdmissionGuard
    batches: tuple[ArrivalBatch, ...]
    issues: tuple[str, ...]
    observed_request_ids: frozenset[str]

    def cohort(self, snap: PublicSnapshot, seed: int) -> PlacementCohort:
        requests = {r.request_id: r for r in snap.admissions}
        state = self.guard.state
        waiters = {p.id: p for p in state.patients if p.status == "waiting"}
        care = {f.batch_id: f for f in self.options.future_care}
        for batch in self.batches:
            if batch.id not in care or len(batch.compatible_units) != 1:
                continue
            assert self.guard.future is not None
            hypothesis = FutureAssumptions(
                declared_at=self.guard.future.declared_at, arrivals=(batch,)
            )
            tape = sample_future(state, hypothesis, seed, 0)
            for event in tape.events:
                assert isinstance(event, FutureArrival)
                patient = event.patient
                if patient.id in self.observed_request_ids or patient.id in requests:
                    raise ValueError("Sampled arrival collides with an observed request")
                waiters[patient.id] = patient
                requests[patient.id] = AdmissionRequest(
                    request_id=patient.id,
                    expected_arrival=patient.waiting_since,
                    arrival_delay=Distribution.point(0),
                    requirements=patient.requirements,
                    care=care[batch.id].care,
                    admission_task_minutes=care[batch.id].admission_task_minutes,
                    provenance=Provenance(
                        obs_id=batch.id,
                        source=self.options.source,
                        event_time=hypothesis.declared_at,
                        available_at=max(self.options.available_at, hypothesis.declared_at),
                    ),
                )
        return PlacementCohort(self, requests, waiters, seed)


def placement_policies(
    options: PlacementOptions,
    guard: AdmissionGuard,
    snapshots: Sequence[PublicSnapshot],
    *,
    hours: int,
) -> dict[str, WardPlacementPolicy]:
    state = guard.state
    if options.available_at > state.at:
        raise ValueError("Placement estimates were unavailable at the forecast origin")
    if guard.future and guard.future.declared_at > state.at:
        raise ValueError("Arrival assumptions were unavailable at the forecast origin")
    wards = {p.unit_id: p for p in options.wards}
    scopes = {s.unit.unit_id: s for s in snapshots}
    if len(wards) != len(options.wards) or not wards.keys() <= scopes.keys():
        raise ValueError("Placement requires unique known wards")
    care = {c.batch_id for c in options.future_care}
    batches = guard.future.arrivals if guard.future else ()
    if len(care) != len(options.future_care) or not care <= {
        b.id for b in batches if wards.keys() & set(b.compatible_units)
    }:
        raise ValueError("Placement care requires distinct declared arrival batches in scope")
    known = {p.id for p in state.patients}
    observed_requests = frozenset(r.request_id for snap in snapshots for r in snap.admissions)
    anticipated = {r.request_id for uid in wards for r in scopes[uid].admissions} - known
    if not options.future_priorities.keys() <= anticipated:
        raise ValueError("Future priorities must refer to distinct named future requests")
    pools = {p.id: p for p in state.pools}
    policies = {}
    for uid, profile in wards.items():
        validity = profile.delay_minutes.valid_horizon_minutes
        if validity is not None and hours * 60 > validity:
            raise ValueError(f"Placement forecast exceeds the calibrated horizon for {uid}")
        relevant = tuple(
            b
            for b in batches
            if uid in b.compatible_units
            and max(b.count_options)
            and min(b.minute_options) < hours * 60
        )
        issues = []
        for batch in relevant:
            if len(batch.compatible_units) != 1:
                issues.append(f"placement_cross_unit_arrival_not_replayed:{batch.id}")
            elif batch.id not in care:
                issues.append(f"placement_future_care_missing:{batch.id}")
        if profile.transport_pool_id:
            pool = pools.get(profile.transport_pool_id)
            if not pool or pool.resource != "transport" or uid not in pool.unit_ids:
                raise ValueError("Unknown or incompatible placement transport pool")
            if len(pool.unit_ids) != 1 or pool.available is None:
                issues.append(f"placement_transport_pool_not_identified:{pool.id}")
            if any(d.transport_pool_id == pool.id for d in state.discharges):
                issues.append(f"placement_transport_shared_with_departures:{pool.id}")
        policies[uid] = WardPlacementPolicy(
            profile, options, guard, relevant, tuple(issues), observed_requests
        )
    return policies


@dataclass(frozen=True)
class PlacementSchedule:
    arrivals: dict[str, int]
    admissions: dict[str, int]
    clean_free: list[int]
    events: list[tuple[int, str, str, str]]
    issues: list[str]


@dataclass(frozen=True)
class PlacementCohort:
    policy: WardPlacementPolicy
    requests: dict[str, AdmissionRequest]
    patients: dict[str, Patient]
    seed: int

    def queue_patients(self, arrivals: Mapping[str, int]) -> dict[str, Patient]:
        # An external patient drawn beyond the last grid point cannot compete yet.
        # Retain all observed origin waiters so the guard can detect cross-unit contention.
        observed = {p.id for p in self.policy.guard.state.patients if p.status == "waiting"}
        patients = {
            rid: p for rid, p in self.patients.items() if rid in observed or rid in arrivals
        }
        for rid, arrival in arrivals.items():
            priority = self.policy.options.future_priorities.get(rid)
            if rid not in patients and priority is not None:
                patients[rid] = Patient(
                    id=rid,
                    status="waiting",
                    compatible_units=(self.policy.profile.unit_id,),
                    requirements=self.requests[rid].requirements,
                    priority=priority,
                    waiting_since=self.policy.guard.state.at + timedelta(hours=arrival),
                )
        return patients

    def schedule(
        self,
        snap: PublicSnapshot,
        free_from: Mapping[str, int],
        departures: Mapping[str, int],
        hours: int,
        provider: SampledProvider,
    ) -> PlacementSchedule:
        policy = self.policy
        uid = snap.unit.unit_id
        state = policy.guard.state
        beds = {b.id: b for b in state.beds if b.unit_id == uid}
        gates = {bid: b.state != "closed" for bid, b in beds.items()}
        reservations = {b.id: b.reserved_for for b in state.beds if b.reserved_for}
        owners = {owner: bid for bid, owner in reservations.items()}
        cap = next(u.staffed_beds for u in state.units if u.id == uid)
        pool_id = policy.profile.transport_pool_id
        capacity = next((p.available for p in state.pools if p.id == pool_id), None)
        calendar = sorted(
            set(policy.guard.future.changes if policy.guard.future else ())
            | set(policy.guard.inherited_changes),
            key=lambda c: (c.minute, c.id),
        )
        arrivals = {}
        issues = list(policy.issues)
        for rid, request in self.requests.items():
            arrival = max(0, hour_index_ceil(snap.as_of, request.expected_arrival)) + provider.draw(
                "arrival", rid, request.arrival_delay
            )
            if arrival >= hours:
                continue
            arrivals[rid] = arrival
        patients = self.queue_patients(arrivals)
        issues.extend(
            f"placement_future_priority_missing:{uid}:{rid}"
            for rid in arrivals
            if rid not in patients
        )
        if cap is None:
            issues.append(f"placement_staffed_beds_unknown:{uid}")
        assigned: dict[str, int] = {}
        held: dict[str, str] = {}
        admissions: dict[str, int] = {}
        events: list[tuple[int, str, str, str]] = []
        clean_free = []
        change_index = 0
        for h in range(hours):
            while change_index < len(calendar) and calendar[change_index].minute <= h * 60:
                change = calendar[change_index]
                change_index += 1
                if isinstance(change, BedAdmissions) and change.bed_id in gates:
                    gates[change.bed_id] = change.admissions_open
                    owner = held.get(change.bed_id)
                    if not change.admissions_open and (
                        (owner and assigned[owner] * 60 >= change.minute)
                        or (change.bed_id in reservations and not owner)
                    ):
                        issues.append(f"placement_gate_changed_in_transit:{uid}:{change.bed_id}")
                if isinstance(change, ResourceChange):
                    if change.resource == "staffed_beds" and change.target_id == uid:
                        # A dip within a coarse slot may cancel an in-flight or inherited
                        # reservation even if staffing recovers before the next grid boundary.
                        committed_at_change = sum(
                            departures.get(s.stay_id, hours) >= change.minute // 60
                            for s in snap.stays
                        ) + len(held.keys() | (reservations.keys() & beds.keys()))
                        pending = any(t * 60 >= change.minute for t in assigned.values()) or any(
                            bid in beds and owner not in assigned
                            for bid, owner in reservations.items()
                        )
                        if pending and change.capacity < committed_at_change:
                            issues.append(
                                f"placement_capacity_changed_in_transit:{uid}:{change.id}"
                            )
                        cap = change.capacity
                    if change.resource == "transport" and change.target_id == pool_id:
                        capacity = change.capacity
            slots = policy.profile.parallel_slots
            if pool_id is not None:
                slots = min(slots, capacity or 0)
            busy = sum(finish > h for finish in assigned.values())
            occupied = sum(departures.get(s.stay_id, hours) >= h for s in snap.stays)
            committed = occupied + len(held.keys() | (reservations.keys() & beds.keys()))
            available = {
                bid
                for bid, ready in free_from.items()
                if ready <= h and gates[bid] and bid not in held
            }
            queue = sorted(
                (
                    patients[rid]
                    for rid, arrival in arrivals.items()
                    if arrival <= h and rid in patients and rid not in assigned
                ),
                key=lambda p: (-p.priority, p.waiting_since, p.id),
            )
            for patient in queue:
                if busy >= slots:
                    break
                reserved = owners.get(patient.id)
                if committed >= (cap or 0) and (reserved not in available or committed != cap):
                    continue
                bed_id = next(
                    (
                        bid
                        for bid in sorted(available)
                        if reservations.get(bid) in (None, patient.id)
                        and (reserved is None or bid == reserved)
                        and compatible(patient, beds[bid])
                    ),
                    None,
                )
                if bed_id is None:
                    continue
                duration = policy.profile.delay_minutes.sample(self.seed, patient.id)
                finish = h + (duration + 59) // 60
                assigned[patient.id] = finish
                held[bed_id] = patient.id
                available.remove(bed_id)
                busy += int(finish > h)
                committed += int(reserved is None)
                events.append((h, "placement_start", patient.id, bed_id))
                if finish < hours:
                    admissions[patient.id] = finish
                    events.append((finish, "admission", patient.id, bed_id))
            clean_free.append(len(available - reservations.keys()))
        return PlacementSchedule(arrivals, admissions, clean_free, events, issues)
