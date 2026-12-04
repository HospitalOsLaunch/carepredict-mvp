"""Public, dated inputs to operational scenarios."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import ceil
from typing import Annotated, Any, Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from hospitalos.operational.contract import Closed, Identifier, instant

from .contract import Minute, Move, Nonneg, Origin, Positive
from .model import STEPS
from .residual_delays import DelayLearning, PendingSlot
from .resource_dynamics import ResourceLearning
from .resource_queue import Inventory, SharedSlot

Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Index = Annotated[float, Field(strict=True, ge=-3, le=3, allow_inf_nan=False)]
Series = Annotated[tuple[Index, ...], Field(min_length=STEPS, max_length=16)]
Readout = Literal["full_state", "work_only", "no_latent", "action_state", "action_observed"]


class Bulletin(Closed):
    """One issued value per forecast half-hour, with zero denoting ordinary activity."""

    issued_at: datetime
    source: Identifier
    programmed_activity: Series
    weather_anomaly: Series
    gathering_activity: Series

    @field_validator("issued_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class Stay(Closed):
    id: Identifier
    unit_id: Identifier
    admitted_at: datetime
    available_at: datetime
    planned: bool
    complex_discharge_at_admission: bool

    @field_validator("admitted_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class DepartureOffer(Closed):
    """A dedicated earlier slot offered to this stay, exercisable at a known appointment."""

    id: Identifier
    resource: Literal["transport", "smr"]
    available_at: datetime
    accept_at: datetime
    slot_at: datetime

    @field_validator("available_at", "accept_at", "slot_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if not self.available_at <= self.accept_at <= self.slot_at:
            raise ValueError(
                "An offered slot must follow its disclosure and acceptance appointment"
            )
        return self


class DepartureBooking(Closed):
    """Dedicated by default. Pending and shared legs carry explicit lower bounds."""

    stay_id: Identifier
    available_at: datetime
    ready_at: datetime
    transport_at: datetime | PendingSlot | SharedSlot
    smr_at: datetime | PendingSlot | SharedSlot
    handoff_median_minutes: Annotated[Positive, Field(le=480)]
    offers: Annotated[tuple[DepartureOffer, ...], Field(max_length=4)] = ()

    @field_validator("transport_at", "smr_at")
    @classmethod
    def slot_utc(
        cls, value: datetime | PendingSlot | SharedSlot
    ) -> datetime | PendingSlot | SharedSlot:
        return instant(value) if isinstance(value, datetime) else value

    @field_validator("available_at", "ready_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    def pending_slots(self) -> list[tuple[str, PendingSlot]]:
        return [
            (resource, slot)
            for resource, slot in (("transport", self.transport_at), ("smr", self.smr_at))
            if isinstance(slot, PendingSlot)
        ]

    def shared_slots(self) -> list[tuple[str, SharedSlot]]:
        return [
            (kind, slot)
            for kind, slot in (("transport", self.transport_at), ("smr", self.smr_at))
            if isinstance(slot, SharedSlot)
        ]

    def earliest(self) -> dict[str, datetime]:
        return {
            "transport": self.transport_at
            if isinstance(self.transport_at, datetime)
            else self.transport_at.earliest_at,
            "smr": self.smr_at if isinstance(self.smr_at, datetime) else self.smr_at.earliest_at,
        }

    def opens_at(self, accepted: tuple[str, ...] = ()) -> datetime:
        """Earliest opening. A pending leg may still delay it."""
        slots = self.earliest()
        for offer in self.offers:
            if offer.id in accepted:
                slots[offer.resource] = offer.slot_at
        return max(self.ready_at, *slots.values())


class Thresholds(Closed):
    minimum_nurses: Nonneg = 0.0
    queue_patients: Annotated[int, Field(strict=True, ge=1)]
    occupied_fraction: Annotated[float, Field(strict=True, gt=0, le=1)]
    outstanding_nursing_minutes: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
    max_added_wait_patient_minutes: Nonneg = 0.0
    max_wait_exceedance_probability: Probability = 0.0


class DirtyBed(Closed):
    bed_id: Identifier
    unit_id: Identifier
    dirty_since: datetime
    started_at: datetime | None = None
    expected_ready_at: datetime | None = None

    @field_validator("dirty_since", "started_at", "expected_ready_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None


class ConfirmedCleaningPriority(Closed):
    unit_id: Identifier
    start_at: datetime
    end_at: datetime
    available_at: datetime

    @field_validator("start_at", "end_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class BedTurnover(Closed):
    observed_at: datetime
    available_at: datetime
    teams: Annotated[int, Field(strict=True, ge=1, le=16)]
    service_minutes: dict[Identifier, Annotated[Positive, Field(ge=1, le=480)]]
    jobs: Annotated[tuple[DirtyBed, ...], Field(max_length=3000)]
    confirmed_priority: ConfirmedCleaningPriority | None = None

    @field_validator("observed_at", "available_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.available_at < self.observed_at:
            raise ValueError("Cleaning data cannot be available before observation")
        if len({(j.unit_id, j.bed_id) for j in self.jobs}) != len(self.jobs):
            raise ValueError("Duplicate dirty bed")
        for j in self.jobs:
            if (
                j.dirty_since > self.observed_at
                or (
                    j.started_at is not None
                    and not j.dirty_since <= j.started_at <= self.observed_at
                )
                or (
                    j.expected_ready_at is not None
                    and (j.started_at is None or j.expected_ready_at <= self.observed_at)
                )
            ):
                raise ValueError("Active cleaning times inconsistent with the observation")
        if sum(j.started_at is not None for j in self.jobs) > self.teams:
            raise ValueError("More cleanings in progress than teams")
        p = self.confirmed_priority
        if p and (
            p.unit_id not in self.service_minutes
            or p.end_at <= p.start_at
            or p.available_at > self.available_at
        ):
            raise ValueError("Require a known, dated cleaning priority in the covered units")
        return self


class CleaningPriority(Closed):
    unit_id: Identifier
    start_min: Minute
    end_min: Minute

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_min <= self.start_min:
            raise ValueError("Cleaning priority requires a positive dispatch window")
        return self


class OperationalControls(Closed):
    moves: Annotated[tuple[Move, ...], Field(max_length=12)] = ()
    cleaning_priority: CleaningPriority | None = None
    departure_offer_ids: Annotated[tuple[Identifier, ...], Field(max_length=2)] = ()

    @classmethod
    def from_issued(cls, arm: dict[str, Any]) -> Self:
        return cls.model_validate(
            {
                "moves": arm["moves"],
                "cleaning_priority": arm.get("cleaning_priority"),
                "departure_offer_ids": tuple(o["id"] for o in arm.get("departure_offers", [])),
            }
        )


class Candidate(OperationalControls):
    id: Identifier
    reference_at: datetime | None = None

    @field_validator("reference_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return instant(value) if value is not None else None

    @model_validator(mode="after")
    def has_action(self) -> Self:
        if not (self.moves or self.cleaning_priority or self.departure_offer_ids):
            raise ValueError("A candidate requires an operational action")
        return self

    def cleaning_at(self, decision: datetime) -> CleaningPriority | None:
        p = self.cleaning_priority
        if p is None:
            return None
        elapsed = (decision - (self.reference_at or decision)).total_seconds() / 60
        if elapsed < 0:
            raise ValueError("Candidate reference follows the decision")
        if p.start_min < elapsed:
            return None
        return p.model_copy(
            update={"start_min": p.start_min - elapsed, "end_min": p.end_min - elapsed}
        )

    def moves_at(self, decision: datetime) -> tuple[Move, ...] | None:
        """Undated plans start relative to the decision. Dated proposals keep their appointments."""
        if self.reference_at is None or self.reference_at == decision:
            return self.moves
        if self.reference_at > decision:
            raise ValueError("Candidate reference follows the decision")
        elapsed = (decision - self.reference_at).total_seconds() / 60
        if any(m.start_min < elapsed for m in self.moves) or (
            self.cleaning_priority is not None and self.cleaning_priority.start_min < elapsed
        ):
            return None
        return tuple(
            m.model_copy(
                update={"start_min": m.start_min - elapsed, "end_min": m.end_min - elapsed}
            )
            for m in self.moves
        )


class TransportCheck(Closed):
    """A reported possible delay, and the time at which dispatch can clarify it."""

    stay_id: Identifier
    known_at: datetime
    answer_by: datetime
    delayed_transport_at: datetime

    @field_validator("known_at", "answer_by", "delayed_transport_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)


class ShiftPlan(Closed):
    """One recorded dispatch window and one change to its cleaning priority."""

    recorded_at: datetime
    start_at: datetime
    end_at: datetime
    planned_unit_id: Identifier | None
    alternative_unit_id: Identifier
    transport_check: TransportCheck | None = None

    @field_validator("recorded_at", "start_at", "end_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return instant(value)

    def priority(self, unit: str, decision: datetime) -> CleaningPriority:
        return CleaningPriority(
            unit_id=unit,
            start_min=(self.start_at - decision).total_seconds() / 60,
            end_min=(self.end_at - decision).total_seconds() / 60,
        )


class ScenarioRequest(Closed):
    origin: Origin
    context: dict[Identifier, Bulletin]
    stays: Annotated[tuple[Stay, ...], Field(max_length=3000)]
    thresholds: dict[Identifier, Thresholds]
    plans: Annotated[tuple[Candidate, ...], Field(max_length=16)] = ()
    generate_plans: bool = True
    samples: Annotated[int, Field(strict=True, ge=8, le=256)] = 64
    seed: Annotated[int, Field(strict=True, ge=0, le=2147483647)] = 17
    alert_probability: Probability = 0.5
    horizon_hours: Literal[4, 8] = 4
    bed_turnover: BedTurnover | None = None
    flow_readout: Readout | None = None
    departure_bookings: Annotated[tuple[DepartureBooking, ...], Field(max_length=64)] = ()
    planning_policy: Literal["standard", "verified_short_actions"] = "standard"
    shift_plan: ShiftPlan | None = None
    delay_learning: DelayLearning | None = None
    shared_resources: Inventory | None = None
    resource_learning: ResourceLearning | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Preserve byte identities of pre-existing replay packets and live retries.
        values: dict[str, Any] = handler(self)
        if self.delay_learning is None:
            values.pop("delay_learning", None)
        if self.shared_resources is None:
            values.pop("shared_resources", None)
        if self.resource_learning is None:
            values.pop("resource_learning", None)
        return values

    @property
    def steps(self) -> int:
        return 2 * self.horizon_hours

    @field_validator("origin")
    @classmethod
    def canonical_origin(cls, value: Origin) -> Origin:
        # Random tape columns follow stable ward identifiers across feed replays.
        return value.model_copy(
            update={
                "wards": tuple(sorted(value.wards, key=lambda w: w.id)),
                "edges": tuple(sorted(value.edges, key=lambda e: (e.source, e.target))),
                "commitments": tuple(sorted(value.commitments, key=lambda c: c.commitment_id)),
            }
        )

    @model_validator(mode="after")
    def ready(self) -> Self:
        from collections import Counter

        ids = {w.id for w in self.origin.wards}
        intervals = self.steps + ceil(self.origin.lag_minutes / 30)
        # Exit uniforms for newly admitted cohorts have shape [time,time,sample,ward].
        if intervals * intervals * self.samples * len(ids) * 8 > 64 * 1024**2:
            raise ValueError("Scenario exceeds the 64 MiB per-request cohort tape budget")
        if set(self.context) != ids or set(self.thresholds) != ids:
            raise ValueError("Require context and thresholds for each ward")
        if any(x.issued_at > self.origin.at for x in self.context.values()):
            raise ValueError("Bulletin was unavailable at forecast origin")
        if any(
            len(series) != self.steps
            for b in self.context.values()
            for series in (b.programmed_activity, b.weather_anomaly, b.gathering_activity)
        ):
            raise ValueError("Require an issued bulletin value for every forecast half-hour")
        if self.bed_turnover is not None:
            t = self.bed_turnover
            if (
                t.observed_at != self.origin.observed_at
                or t.available_at > self.origin.at
                or set(t.service_minutes) != ids
            ):
                raise ValueError(
                    "Cleaning census must match the last measurement and be known at decision"
                )
            dirty = Counter(j.unit_id for j in t.jobs)
            if set(dirty) - ids or any(
                dirty[w.id] + self.origin.history[-1].wards[w.id].occupied > w.beds
                for w in self.origin.wards
            ):
                raise ValueError("Dirty and occupied beds exceed the declared ward capacity")
        used = {s.id for s in self.stays}
        if len(used) != len(self.stays) or any(
            s.unit_id not in ids
            or s.admitted_at > self.origin.observed_at
            or not s.admitted_at <= s.available_at <= self.origin.at
            for s in self.stays
        ):
            raise ValueError("Stay identity or receipt time inconsistent with origin")
        bookings = {b.stay_id for b in self.departure_bookings}
        if len(bookings) != len(self.departure_bookings) or bookings - used:
            raise ValueError("A departure booking requires one unique stay in the observed census")
        offers = {}
        by_stay = {s.id: s for s in self.stays}
        for b in self.departure_bookings:
            if not (
                by_stay[b.stay_id].admitted_at <= b.ready_at <= self.origin.observed_at
                and b.ready_at <= b.available_at <= self.origin.at
            ):
                raise ValueError("Departure readiness must already be observed and available")
            if b.pending_slots() and self.delay_learning is None:
                raise ValueError("A pending slot requires local delay history")
            for offer in b.offers:
                original = b.earliest()[offer.resource]
                if (
                    offer.id in offers
                    or offer.slot_at >= original
                    or offer.available_at > self.origin.at
                ):
                    raise ValueError("Require a unique, already offered, earlier dedicated slot")
                offers[offer.id] = (b.stay_id, offer.resource)
        if self.shared_resources:
            self.shared_resources.check(self)
        elif any(b.shared_slots() for b in self.departure_bookings):
            raise ValueError("Shared requests require a physical inventory")
        if self.resource_learning:
            self.resource_learning.check(self)
        elif any(
            slot.hold_minutes == "learned"
            for b in self.departure_bookings
            for _, slot in b.shared_slots()
        ):
            raise ValueError("Learned occupations require resource history")
        if self.delay_learning:
            self.delay_learning.check(self)
        if (
            self.bed_turnover
            and any(
                j.started_at is not None and j.expected_ready_at is None
                for j in self.bed_turnover.jobs
            )
            and not (
                self.delay_learning
                and any(r.resource == "cleaning" for r in self.delay_learning.history)
            )
        ):
            raise ValueError("Active work requires an ETA or a learned cleaning duration")
        if self.shift_plan is not None:
            self.check_shift_plan(ids)
        counts = Counter(s.unit_id for s in self.stays)
        for u, r in self.origin.history[-1].wards.items():
            if counts[u] != r.occupied or not float(r.waiting).is_integer():
                raise ValueError("Simulation requires a complete integer initial census")
        if len({p.id for p in self.plans}) != len(self.plans) or any(
            p.id == "no_op" or p.id.startswith("auto-") for p in self.plans
        ):
            raise ValueError("Distinct plan identifiers required; no_op is implicit")
        for p in self.plans:
            accepted = p.departure_offer_ids
            if any(key not in offers for key in accepted) or len(
                {offers[key] for key in accepted}
            ) != len(accepted):
                raise ValueError("Unknown or conflicting dedicated departure offer")
            if any(
                o.accept_at > self.origin.at + timedelta(hours=self.horizon_hours)
                for b in self.departure_bookings
                for o in b.offers
                if o.id in accepted
            ):
                raise ValueError("Acceptance appointment extends beyond the forecast")
            priority = p.cleaning_at(self.origin.at)
            if p.cleaning_priority is not None and (
                self.bed_turnover is None or p.cleaning_priority.unit_id not in ids
            ):
                raise ValueError(
                    "Cleaning priority requires an observed cleaning census and known ward"
                )
            if priority is not None and priority.end_min > self.horizon_hours * 60:
                raise ValueError("Cleaning priority extends beyond the forecast")
            aligned = p.moves_at(self.origin.at)
            if aligned is not None:
                self.check_plan(aligned)
        return self

    def check_shift_plan(self, units: set[str]) -> None:
        plan = self.shift_plan
        assert plan is not None
        if (
            self.horizon_hours != 4
            or len(units) != 2
            or self.bed_turnover is None
            or self.generate_plans
            or self.plans
        ):
            raise ValueError(
                "A shift comparison requires two wards, H4, a cleaning census and no other plans"
            )
        if (
            plan.alternative_unit_id not in units
            or (plan.planned_unit_id is not None and plan.planned_unit_id not in units)
            or plan.alternative_unit_id == plan.planned_unit_id
        ):
            raise ValueError("Require one change of cleaning priority within the observed wards")
        at = self.origin.at
        if plan.start_at < at:
            raise ValueError("The shift window has already started")
        if not plan.recorded_at <= at <= plan.start_at < plan.end_at <= at + timedelta(hours=4):
            raise ValueError(
                "Record the initial plan by the decision and compare a future window within H4"
            )
        check = plan.transport_check
        if check is not None:
            booking = next((b for b in self.departure_bookings if b.stay_id == check.stay_id), None)
            if (
                booking is None
                or not booking.available_at <= check.known_at <= at
                or not check.known_at <= check.answer_by <= check.delayed_transport_at
                or check.delayed_transport_at <= booking.earliest()["transport"]
            ):
                raise ValueError(
                    "A transport check needs a known booking, later slot and dated answer"
                )

    def control_starts(self, controls: OperationalControls) -> list[datetime]:
        starts = [self.origin.at + timedelta(minutes=m.start_min) for m in controls.moves]
        priority = controls.cleaning_priority
        if priority:
            starts.append(self.origin.at + timedelta(minutes=priority.start_min))
        starts.extend(
            o.accept_at
            for b in self.departure_bookings
            for o in b.offers
            if o.id in controls.departure_offer_ids
        )
        return starts

    def check_plan(self, moves: tuple[Move, ...]) -> None:
        if any(m.end_min > 60 * self.horizon_hours for m in moves):
            raise ValueError("Nursing loan extends beyond the forecast")
        commitments = self.origin.decision_commitments(60 * self.horizon_hours)
        combined = commitments + moves
        self.origin.check_moves(combined)
        for t in sorted(
            {
                0.0,
                *(
                    v
                    for m in combined
                    for v in (m.start_min, m.end_min)
                    if v < 60 * self.horizon_hours
                ),
            }
        ):
            for w in self.origin.wards:
                existing = w.nurses + sum(
                    (int(m.target == w.id) - int(m.source == w.id)) * m.fte
                    for m in commitments
                    if m.start_min <= t < m.end_min
                )
                delta = sum(
                    (int(m.target == w.id) - int(m.source == w.id)) * m.fte
                    for m in moves
                    if m.start_min <= t < m.end_min
                )
                if existing + delta + 1e-9 < min(existing, self.thresholds[w.id].minimum_nurses):
                    raise ValueError("Plan worsens a unit below its declared minimum staffing")
