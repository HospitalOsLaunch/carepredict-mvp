"""Extend the frozen V6 resident trajectory with the ward's dated admission schedule."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from hospitalos.decision_support.clock import local_hour
from hospitalos.decision_support.contracts import AdmissionRequest, Plan, PublicSnapshot
from hospitalos.decision_support.reference_forecaster import (
    SKILLS,
    ForecastConfig,
    ReferenceForecaster,
    Run,
    SampledProvider,
)

from .placement import PlacementCohort, WardPlacementPolicy


@dataclass
class PlacementRun(Run):
    placement: PlacementCohort


class WardForecaster(ReferenceForecaster):
    def __init__(self, policy: WardPlacementPolicy | None):
        self.policy = policy

    def runs(
        self,
        snapshot: PublicSnapshot,
        plan: Plan,
        config: ForecastConfig,
        drop_unconfirmed: bool = False,
    ) -> list[Run]:
        if self.policy is None:
            return super().runs(snapshot, plan, config, drop_unconfirmed)
        # V6 owns departures, bed cleaning, resident care and the staffing roster.
        # Removing incoming requests leaves all of those processes unchanged.
        residents = snapshot.model_copy(update={"admissions": ()})
        base = super().runs(residents, plan, config, drop_unconfirmed)
        return [
            _place(snapshot, run, config, self.policy.cohort(snapshot, seed), seed)
            for run, seed in zip(base, config.seeds, strict=True)
        ]


def _care(requests: list[AdmissionRequest], skill: str, is_day: bool) -> int:
    return sum(
        next(
            (
                c.day_minutes_per_hour if is_day else c.night_minutes_per_hour
                for c in req.care
                if c.skill == skill
            ),
            0,
        )
        for req in requests
    )


def _place(
    snapshot: PublicSnapshot, base: Run, config: ForecastConfig, cohort: PlacementCohort, seed: int
) -> PlacementRun:
    ready = {bed: min(times) for bed, times in base.bed_clean_at.items()}
    placed = cohort.schedule(snapshot, ready, base.departures, base.hours, SampledProvider(seed))
    run = PlacementRun(**vars(base), placement=cohort)
    run.admissions = placed.admissions
    run.arrivals = placed.arrivals
    run.events.extend(placed.events)
    run.violations.extend(placed.issues)
    run.clean_free = placed.clean_free
    day = config.profile["day_local_hours"]
    for h in range(run.hours):
        is_day = day["start"] <= local_hour(config.start + timedelta(hours=h)) < day["end"]
        in_unit = [cohort.requests[rid] for rid, at in run.admissions.items() if at <= h]
        waiting = [
            cohort.requests[rid]
            for rid, at in run.arrivals.items()
            if at <= h < run.admissions.get(rid, run.hours)
        ]
        run.waiting[h] = len(waiting)
        for skill in SKILLS:
            task = sum(
                cohort.requests[rid].admission_task_minutes
                for rid, at in run.admissions.items()
                if at == h and skill == "IDE"
            )
            run.demand[skill][h] += _care(in_unit, skill, is_day) + task
            demand = run.demand[skill][h]
            staff = run.staff_scheduled[skill][h] + run.staff_extra[skill][h]
            # Admission tasks require one person. Existing simultaneous-task
            # deficits persist; added demand may exhaust the remaining capacity.
            previous = run.uncovered_skill[skill][h]
            deficit = max(previous, demand - 60 * staff)
            if staff == 0:
                run.shortfall[h] += task
            run.staff_required[skill][h] = max(run.staff_required[skill][h], (demand + 59) // 60)
            unpaid = _care(waiting, skill, is_day)
            run.uncovered_unit[h] += deficit - previous
            run.uncovered_skill[skill][h] = deficit + unpaid
            run.uncovered_waiting[h] += unpaid
    if run.hours:
        owed = sum(
            cohort.requests[rid].admission_task_minutes
            for rid in run.arrivals.keys() - run.admissions.keys()
        )
        run.uncovered_waiting[-1] += owed
        run.uncovered_skill["IDE"][-1] += owed
    return run
