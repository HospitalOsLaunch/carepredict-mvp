"""Verify each native hourly trajectory against public bed limits shared with the minute engine."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from hospitalos.decision_support.contracts import PublicSnapshot
from hospitalos.decision_support.reference_forecaster import Run
from hospitalos.hybrid.models import Patient, State, compatible, discharge_blockers
from hospitalos.hybrid.scenarios import BedAdmissions, Change, FutureAssumptions, ResourceChange

from .placement_forecast import PlacementRun


def _priority(patient: Patient) -> tuple[int, float, str]:
    return -patient.priority, patient.waiting_since.timestamp(), patient.id


@dataclass(frozen=True)
class AdmissionGuard:
    state: State
    future: FutureAssumptions | None = None
    inherited_changes: tuple[BedAdmissions, ...] = ()

    def reasons(self, snapshot: PublicSnapshot, runs: Sequence[Run]) -> tuple[str, ...]:
        if snapshot.as_of != self.state.at or snapshot.unit.unit_id not in {
            u.id for u in self.state.units
        }:
            raise ValueError("Admission bounds must use the native forecast origin and unit")
        # Revalidate the merged calendar; a conflicting scheduled capacity is ambiguous.
        original = self.future or FutureAssumptions(declared_at=self.state.at)
        if original.declared_at > self.state.at:
            raise ValueError("Admission calendar was unavailable at the origin")
        supplemental = tuple(dict.fromkeys(self.inherited_changes))
        calendar = FutureAssumptions(
            declared_at=original.declared_at,
            arrivals=original.arrivals,
            changes=(*original.changes, *(c for c in supplemental if c not in original.changes)),
        )
        units = {u.id for u in self.state.units}
        beds = {b.id for b in self.state.beds}
        pools = {p.id: p.resource for p in self.state.pools}
        for c in calendar.changes:
            if isinstance(c, BedAdmissions):
                known = c.bed_id in beds
            elif c.resource in {"staffed_beds", "cleaning_teams"}:
                known = c.target_id in units
            else:
                known = pools.get(c.target_id) == c.resource
            if not known:
                raise ValueError("Unknown admission calendar target")
        if any(not set(b.compatible_units) <= units for b in calendar.arrivals):
            raise ValueError("Unknown arrival unit in admission calendar")
        changes = sorted(calendar.changes, key=lambda c: (c.minute, c.id))
        issues: set[str] = set()
        uid = snapshot.unit.unit_id
        for run in runs:
            if any(
                uid in batch.compatible_units
                and (not isinstance(run, PlacementRun) or batch not in run.placement.policy.batches)
                and max(batch.count_options) > 0
                and min(batch.minute_options) < run.hours * 60
                for batch in calendar.arrivals
            ):
                issues.add(f"external_arrival_not_in_h24:{uid}")
            issues.update(self._run_reasons(snapshot, run, changes))
        return tuple(sorted(issues))

    def _run_reasons(
        self,
        snap: PublicSnapshot,
        run: Run,
        changes: Sequence[Change],
    ) -> set[str]:
        uid = snap.unit.unit_id
        unit = next(u for u in self.state.units if u.id == uid)
        beds = {b.id: b for b in self.state.beds if b.unit_id == uid}
        waiters = {p.id: p for p in self.state.patients if p.status == "waiting"}
        reservations = {b.id: b.reserved_for for b in self.state.beds if b.reserved_for is not None}
        requests = {r.request_id: r for r in snap.admissions}
        if isinstance(run, PlacementRun):
            waiters = run.placement.queue_patients(run.arrivals)
            requests = run.placement.requests
        issues: set[str] = set()
        present = {p.id: p for p in self.state.patients if p.status == "admitted"}
        logistics = {d.id: d for d in self.state.discharges}
        for pid in run.departures:
            patient = present.get(pid)
            if patient is None or patient.bed_id not in beds:
                issues.add(f"departure_not_in_shared_unit:{uid}:{pid}")
                continue
            problems = discharge_blockers(self.state, patient)
            issues.update(f"departure_blocked:{uid}:{pid}:{why}" for why in problems)
            d = logistics.get(pid)
            if not problems and d and (d.transport_required or d.downstream_required):
                # These ward paths do not allocate the minute-level shared pool and
                # cannot establish the timing of a binding departure across units.
                issues.add(f"departure_resource_timeline_not_replayed:{uid}:{pid}")
        horizon = 60 * run.hours
        relevant = [c for c in changes if c.minute < horizon]
        for c in relevant:
            if isinstance(c, BedAdmissions):
                if (
                    c.bed_id in beds
                    and beds[c.bed_id].state == "closed"
                    and c.admissions_open
                    and any(
                        set(req.requirements) <= set(beds[c.bed_id].capabilities)
                        and run.admissions.get(req.request_id, run.hours) * 60 >= c.minute
                        for req in requests.values()
                        if req.request_id in run.arrivals
                    )
                ):
                    issues.add(f"bed_reopening_requires_h24_cleaning:{uid}:{c.bed_id}")
                continue
            if (
                c.resource == "cleaning_teams"
                and c.target_id == uid
                and c.capacity != unit.cleaning_teams
                and (any(b.status == "dirty" for b in snap.beds) or run.departures)
            ):
                # Future capacity may advance a job which H24 did not start.
                issues.add(f"future_cleaning_capacity_not_in_h24:{uid}:{c.id}")
            if c.resource in ("transport", "downstream"):
                pool = next(p for p in self.state.pools if p.id == c.target_id)
                if (
                    uid in pool.unit_ids
                    and c.capacity != pool.available
                    and any(st.medical_authorization == "authorized" for st in snap.stays)
                ):
                    issues.add(f"future_logistics_capacity_not_in_h24:{uid}:{c.id}")
        for bed_id, cause, start, duration in run.cleaning_jobs:
            if cause == "in_progress":
                continue
            cap = unit.cleaning_teams
            open_for_cleaning = beds[bed_id].state != "closed"
            for change in relevant:
                if change.minute > 60 * start:
                    break
                if isinstance(change, BedAdmissions) and change.bed_id == bed_id:
                    open_for_cleaning = change.admissions_open
                elif (
                    isinstance(change, ResourceChange)
                    and change.resource == "cleaning_teams"
                    and change.target_id == uid
                ):
                    cap = change.capacity
            concurrent = sum(t <= start < t + n for _, _, t, n in run.cleaning_jobs)
            if cap is None or concurrent + int(duration == 0) > cap:
                issues.add(f"cleaning_team_limit_at_start:{uid}:{bed_id}:h{start}")
            if not open_for_cleaning:
                issues.add(f"cleaning_gate_closed:{uid}:{bed_id}:h{start}")
        assignments = {pid: h for h, k, pid, _ in run.events if k == "placement_start"}
        for h, kind, pid, bid in sorted(run.events):
            if kind not in {"admission", "placement_start"}:
                continue
            minute = h * 60
            cap = unit.staffed_beds
            opened = beds[bid].state != "closed"
            for c in relevant:
                if c.minute > minute:
                    break
                if isinstance(c, BedAdmissions) and c.bed_id == bid:
                    opened = c.admissions_open
                elif (
                    isinstance(c, ResourceChange)
                    and c.resource == "staffed_beds"
                    and c.target_id == uid
                ):
                    cap = c.capacity
            if not opened:
                issues.add(f"admission_gate_closed:{uid}:{bid}:h{h}")
            # A native stay consumes its staffing slot through the departure hour.
            occupants = sum(run.departures.get(s.stay_id, run.hours) >= h for s in snap.stays)
            admitted = {j for j, k in run.admissions.items() if k <= h}
            claimed = admitted | {rid for rid, start in assignments.items() if start <= h}
            reserved_elsewhere = sum(
                b in beds and owner not in claimed for b, owner in reservations.items()
            )
            if cap is None or occupants + len(claimed) + reserved_elsewhere > cap:
                issues.add(f"staffed_bed_limit_at_admission:{uid}:h{h}")
            if (
                reservations.get(bid) not in (None, pid)
                or pid in reservations.values()
                and reservations.get(bid) != pid
            ):
                issues.add(f"admission_conflicts_with_reservation:{uid}:{bid}:h{h}")
            # At an hourly tie, only a patient still waiting after the slot can have
            # lost this bed to an incompatible queue policy. Reservations take priority.
            if (kind == "admission" and isinstance(run, PlacementRun)) or reservations.get(
                bid
            ) == pid:
                continue
            chosen = waiters.get(pid)
            for rid, arrival in run.arrivals.items():
                if (
                    rid not in waiters
                    and rid not in claimed
                    and arrival <= h
                    and set(requests[rid].requirements) <= set(beds[bid].capabilities)
                ):
                    issues.add(f"unknown_future_waiting_priority:{uid}:{bid}:h{h}")
            for other_id, other in waiters.items():
                if (
                    other_id in claimed
                    or run.arrivals.get(other_id, 0) > h
                    or not compatible(other, beds[bid])
                ):
                    continue
                if other_id in reservations.values() and reservations.get(bid) != other_id:
                    continue
                if chosen is None or _priority(other) < _priority(chosen):
                    reason = (
                        "unresolved_cross_unit_priority"
                        if other_id not in requests
                        else "waiting_priority_conflict"
                    )
                    issues.add(f"{reason}:{uid}:{bid}:h{h}")
        return issues
