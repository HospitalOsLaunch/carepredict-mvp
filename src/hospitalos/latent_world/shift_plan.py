"""Interpret a paired cleaning-priority comparison at the time it reaches the cadre."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .scenario_contract import ScenarioRequest, ShiftPlan


def delayed_transport(req: ScenarioRequest) -> ScenarioRequest | None:
    check = req.shift_plan.transport_check if req.shift_plan else None
    if check is None:
        return None
    original = next(b for b in req.departure_bookings if b.stay_id == check.stay_id)
    delayed = original.model_copy(update={"transport_at": check.delayed_transport_at})
    bookings = tuple(delayed if b.stay_id == check.stay_id else b for b in req.departure_bookings)
    return req.model_copy(update={"departure_bookings": bookings})


def shift_evidence(change: dict[str, Any]) -> dict[str, Any]:
    verification = change["verification"]
    # Estimates come from the independent paired draws. A limit crossed on either
    # draw set blocks the change, even if the second estimate is more favourable.
    effects = {
        uid: {
            **effect,
            "requires_review": effect["requires_review"]
            or change["unit_wait_effects"][uid]["requires_review"],
        }
        for uid, effect in verification["unit_wait_effects"].items()
    }
    return {
        "supports_change": not (change["requires_unit_review"] or change["benefit_unconfirmed"]),
        "gain_patient_minutes": verification["gain_vs_no_op"],
        "gain_lower_95": verification["gain_lower_95"],
        "unit_wait_effects": effects,
    }


def shift_status(
    plan: ShiftPlan, nominal: dict[str, Any], delayed: dict[str, Any] | None, issued: datetime
) -> str:
    if issued >= plan.start_at:
        return "window_closed"
    if delayed is not None and nominal["supports_change"] != delayed["supports_change"]:
        check = plan.transport_check
        assert check is not None
        return (
            "confirm_transport" if issued < check.answer_by < plan.start_at else "keep_unresolved"
        )
    if nominal["supports_change"]:
        return "change_supported"
    if any(e["requires_review"] for e in nominal["unit_wait_effects"].values()):
        return "keep_unit_limit"
    return "keep_unconfirmed"


def review_shift(
    req: ScenarioRequest, result: dict[str, Any], delayed: dict[str, Any] | None, issued: datetime
) -> dict[str, Any]:
    """Interpret independently computed full scenario reports."""

    def evidence(report: dict[str, Any]) -> dict[str, Any]:
        return shift_evidence(next(p for p in report["plans"] if p["id"] == "shift-change"))

    return review_evidence(req, evidence(result), evidence(delayed) if delayed else None, issued)


def review_evidence(
    req: ScenarioRequest, nominal: dict[str, Any], delayed: dict[str, Any] | None, issued: datetime
) -> dict[str, Any]:
    plan, census = req.shift_plan, req.bed_turnover
    assert plan is not None and census is not None
    # A rule available at the same point lits: prioritise the unit of the oldest
    # queued cleaning job. A tie across units or an empty queue preserves the plan.
    queued = [j for j in census.jobs if j.started_at is None]
    oldest = min((j.dirty_since for j in queued), default=None)
    first_units = {j.unit_id for j in queued if j.dirty_since == oldest}
    inherited = census.confirmed_priority
    already_planned = (
        plan.planned_unit_id is None
        and inherited is not None
        and (
            inherited.unit_id == plan.alternative_unit_id
            and inherited.start_at <= plan.start_at
            and inherited.end_at >= plan.end_at
        )
    )
    rule_changes = (
        first_units == {plan.alternative_unit_id} and issued < plan.start_at and not already_planned
    )
    stay_units = {s.id: s.unit_id for s in req.stays}
    return {
        **plan.model_dump(mode="json"),
        "status": shift_status(plan, nominal, delayed, issued),
        "nominal": nominal,
        "delayed": delayed,
        "samples": req.samples,
        "rule_plan_id": "shift-change" if rule_changes else "no_op",
        "limits": {
            uid: {
                "added_minutes": t.max_added_wait_patient_minutes,
                "exceedance_probability": t.max_wait_exceedance_probability,
            }
            for uid, t in req.thresholds.items()
        },
        "bookings": [
            {
                "stay_id": b.stay_id,
                "unit_id": stay_units[b.stay_id],
                "transport_at": b.earliest()["transport"].isoformat(),
                "smr_at": b.earliest()["smr"].isoformat(),
            }
            for b in req.departure_bookings
        ],
    }
