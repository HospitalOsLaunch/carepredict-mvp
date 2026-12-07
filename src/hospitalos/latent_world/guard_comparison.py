"""Read-only, paired alternatives for an issued decision. Never publishes an order."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import product
from typing import Any, NamedTuple

import numpy as np

from . import scenarios as sim
from .contract import Move
from .model import GraphWorld
from .risk_bounds import BULLETIN_ALPHA
from .scenario_contract import CleaningPriority, OperationalControls, ScenarioRequest

JSON = dict[str, Any]
LIMIT = 40


class Option(NamedTuple):
    controls: OperationalControls
    dispatch: str | None = None


def issued(plan: JSON) -> Option:
    return Option(
        OperationalControls.from_issued(plan), (plan.get("dispatch") or {}).get("priority_unit")
    )


def interleave(*groups: Iterator[Option]) -> Iterator[Option]:
    active = list(groups)
    while active:
        for group in active.copy():
            item = next(group, None)
            if item is None:
                active.remove(group)
            else:
                yield item


def menu(req: ScenarioRequest, result: JSON) -> list[Option]:
    """Always retain the two comparators. Respect closed menus and dated commitments."""
    plans = {p["id"]: p for p in result["plans"]}
    base, engine = issued(plans["no_op"]), issued(plans[result["selected_plan"]])
    seen = dict.fromkeys([base, engine])
    existing = [issued(p) for p in plans.values() if p.get("executable_at_issue", True)]
    if not req.generate_plans or req.shift_plan:
        return list(dict.fromkeys([*seen, *existing]))
    at = datetime.fromisoformat(result["issued_at"])
    first = max(0, 30 * math.ceil((at - req.origin.at).total_seconds() / 1800))
    end = req.horizon_hours * 60
    # Draw from each family in turn so adding wards cannot crowd out combined plans.
    moves: list[tuple[Move, ...]] = []
    for start, duration, dose in [
        (first, 60, 0.5),
        (first + 30, 90, 1.0),
        (first, 180, 1.0),
        (first + 60, 30, 0.5),
    ]:
        if start + duration > end:
            continue
        for edge in req.origin.edges:
            loan = (
                Move(
                    source=edge.source,
                    target=edge.target,
                    fte=dose,
                    start_min=start,
                    end_min=start + duration,
                ),
            )
            try:
                req.check_plan(loan)
            except ValueError:
                continue
            moves.append(loan)
    cleaning = list(
        dict.fromkeys(
            o.controls.cleaning_priority for o in existing if o.controls.cleaning_priority
        )
    )
    if req.bed_turnover and first + 60 <= end:
        cleaning.extend(
            CleaningPriority(unit_id=w.id, start_min=first, end_min=first + 60)
            for w in req.origin.wards
        )
    dispatch = [
        Option(OperationalControls(departure_offer_ids=o.controls.departure_offer_ids), o.dispatch)
        for o in existing
        if o.dispatch or o.controls.departure_offer_ids
    ]

    def combine(
        loan: tuple[Move, ...] = (),
        clean: CleaningPriority | None = None,
        slot: Option | None = None,
    ) -> Option:
        return Option(
            OperationalControls(
                moves=loan,
                cleaning_priority=clean,
                departure_offer_ids=slot.controls.departure_offer_ids if slot else (),
            ),
            slot.dispatch if slot else None,
        )

    # Rotate the fast-changing dimension too. A bounded prefix of a Cartesian
    # product would otherwise always draw the same first unit or time window.
    def varied(items: list[Any]) -> list[Any]:
        if len(items) <= 4:
            return items
        return [
            items[i]
            for offset in range((len(items) + 3) // 4)
            for i in range(offset, len(items), (len(items) + 3) // 4)
        ]

    loans = varied(moves)
    groups = (
        iter(existing),
        (combine(m) for m in loans),
        (combine(clean=c) for c in cleaning),
        iter(dispatch),
        (combine(m, c) for m, c in zip(loans, cleaning, strict=False)),
        (combine(m, slot=d) for m, d in zip(loans, dispatch, strict=False)),
        (combine(clean=c, slot=d) for c, d in product(cleaning, dispatch)),
        (
            combine(m, cleaning[i % len(cleaning)], dispatch[i % len(dispatch)])
            for i, m in enumerate(loans)
            if cleaning and dispatch
        ),
        (combine(m, c) for m, c in product(loans, cleaning)),
        (combine(m, slot=d) for m, d in product(loans, dispatch)),
    )
    confirmed = req.bed_turnover.confirmed_priority if req.bed_turnover else None
    for candidate in interleave(*groups):
        clean = candidate.controls.cleaning_priority
        if (
            confirmed
            and clean
            and clean.unit_id != confirmed.unit_id
            and req.origin.at + timedelta(minutes=clean.start_min) < confirmed.end_at
            and req.origin.at + timedelta(minutes=clean.end_min) > confirmed.start_at
        ):
            continue
        if all(t >= at for t in req.control_starts(candidate.controls)):
            seen[candidate] = None
        if len(seen) >= LIMIT:
            break
    return list(seen)


def waits(
    req: ScenarioRequest, model: GraphWorld, weights: JSON, options: list[Option]
) -> list[sim.Array]:
    mode = sim.validate_scenario_heads(req, weights)
    tape = sim.common_tape(req, weights)
    paths: dict[tuple[Move, ...], sim.Array] = {}
    values = []
    for controls, priority in options:
        moves = controls.moves
        if moves not in paths:
            paths[moves] = sim._flow_latent(req, model, moves, mode)
        offers = controls.departure_offer_ids
        path = sim.simulate(
            req,
            model,
            moves,
            weights,
            tape,
            controls.cleaning_priority,
            offers,
            latent=paths[moves],
            allocation=tape.census.dispatch(req, offers, priority),
        )
        bridge = len(path) - req.steps
        values.append(
            sim.wait_by_unit(req, path[bridge:], path[bridge - 1, :, :, :3] if bridge else None)
        )
    return values


def effects(
    req: ScenarioRequest,
    delta: sim.Array,
    *,
    comparisons: int | None = None,
    same_plan: bool = False,
) -> JSON:
    total = delta.sum(axis=1)
    return {
        "minutes": float(total.mean()),
        "worse": float((total > 0).mean()),
        "interval": np.quantile(total, [0.05, 0.95]).tolist(),
        "units": sim.unit_wait_effects(
            req, delta, risk_comparisons=comparisons, same_plan=same_plan
        ),
    }


def compare(
    req: ScenarioRequest, result: JSON, model: GraphWorld, weights: JSON, history: list[JSON]
) -> JSON:
    plans = {p["id"]: p for p in result["plans"]}
    selected = plans[result["selected_plan"]]
    options = menu(req, result)
    engine = options.index(issued(selected))
    estimates = waits(req, model, weights, options)
    # Fail closed if an older archive cannot be reproduced by this simulator.
    for index, plan in ((0, plans["no_op"]), (engine, selected)):
        if not math.isclose(
            float(estimates[index].sum(axis=1).mean()),
            plan["expected_wait_patient_minutes"],
            rel_tol=1e-6,
            abs_tol=1e-5,
        ):
            raise ValueError("Cette version ne reproduit pas la prévision archivée.")
    # Freeze every displayed ordered contrast before inspecting verification draws.
    # Self comparisons are exact. When the engine maintains, both tabs are duplicates.
    references = (("base", 0), ("engine", engine))
    comparisons = len(req.origin.wards) * (len(options) - 1) * len({0, engine})
    seed = (req.seed + 104729) % 2**31
    # Keep historical effects readable even if a selection audit used this seed.
    reused = any((p.get("verification") or {}).get("seed") == seed for p in plans.values())
    metadata: JSON = (
        {"risk_unavailable": "reused_verification_seed"}
        if reused
        else {
            "risk_scope": {
                "scope": "single_bulletin",
                "method": "clopper_pearson_bonferroni",
                "confidence_level": 1 - BULLETIN_ALPHA,
                "comparisons": comparisons,
            }
        }
    )
    check = waits(req.model_copy(update={"seed": seed}), model, weights, options)
    offers = {o.id: o for b in req.departure_bookings for o in b.offers}
    rows = []
    for i, (controls, priority) in enumerate(options):
        rows.append(
            dict(
                id=i,
                moves=[m.model_dump() for m in controls.moves],
                cleaning=controls.cleaning_priority.model_dump()
                if controls.cleaning_priority
                else None,
                dispatch=priority,
                offers=[
                    {
                        "resource": offers[k].resource,
                        "accept_at": offers[k].accept_at.isoformat(),
                        "slot_at": offers[k].slot_at.isoformat(),
                        "id": k,
                    }
                    for k in controls.departure_offer_ids
                ],
                estimate=float((estimates[i] - estimates[0]).sum(axis=1).mean()),
                **{
                    key: effects(
                        req,
                        check[i] - check[j],
                        comparisons=None if reused else comparisons,
                        same_plan=i == j,
                    )
                    for key, j in references
                },
            )
        )
    return {
        "mode": result["mode"],
        "forecast_id": result["forecast_id"],
        "hospital": req.origin.hospital_id,
        "observed_at": req.origin.observed_at.isoformat(),
        "decision_at": req.origin.at.isoformat(),
        "issued_at": result["issued_at"],
        "hours": req.horizon_hours,
        "samples": req.samples,
        "verification_seed": seed,
        **metadata,
        "engine": engine,
        "engine_status": result.get("recommendation_status", "comparison_only"),
        "original_minutes": float(selected["expected_wait_patient_minutes"]),
        "units": [
            {
                "id": w.id,
                "waiting": req.origin.history[-1].wards[w.id].waiting,
                "limit": req.thresholds[w.id].max_added_wait_patient_minutes,
                "probability": req.thresholds[w.id].max_wait_exceedance_probability,
            }
            for w in req.origin.wards
        ],
        "signal": signal(req, history),
        "options": sorted(rows, key=lambda p: p["estimate"]),
        "restricted": not req.generate_plans,
        "comparison_only": True,
        "qualification_scope": {
            "comparison": "single_bulletin",
            "policy": "not_qualified",
        },
    }


def signal(req: ScenarioRequest, history: list[JSON]) -> JSON:
    """Queue discrepancies against maintained plans. Never interpret as calibrated drift."""
    half = timedelta(minutes=30)
    frames = {f.at: f for f in req.origin.history}
    readings = []
    for at in (req.origin.observed_at, req.origin.observed_at - half):
        if at not in frames:
            break
        # Live receipt can shift the first target a few minutes off the physical clock.
        matches = [
            r
            for r in history
            if r["unit_ids"] == [w.id for w in req.origin.wards]
            and r["hospital_id"] == req.origin.hospital_id
            and r["horizon_hours"] == req.horizon_hours
            and datetime.fromisoformat(r["observed_at"]) == at - half
            and datetime.fromisoformat(r["issued_at"]) < at
            and abs(datetime.fromisoformat(r["target_times"][0]) - at) <= timedelta(minutes=5)
        ]
        if not matches:
            break
        prev = max(matches, key=lambda r: r["issued_at"])
        plan = next(p for p in prev["plans"] if p["id"] == "no_op")
        for j, u in enumerate(prev["unit_ids"]):
            actual = frames[at].wards[u].waiting
            lo, hi = plan["lower90"][0][j][0], plan["upper90"][0][j][0]
            readings.append(
                {
                    "unit": u,
                    "at": at.isoformat(),
                    "target": prev["target_times"][0],
                    "actual": actual,
                    "low": lo,
                    "high": hi,
                    "direction": 1 if actual > hi else -1 if actual < lo else 0,
                }
            )
    current = [
        r for r in readings if r["at"] == req.origin.observed_at.isoformat() and r["direction"]
    ]
    repeated = any(
        a["unit"] == b["unit"] and a["direction"] == b["direction"] and a["at"] != b["at"]
        for a in current
        for b in readings
    )
    return {
        "level": "repeat"
        if repeated
        else "watch"
        if current
        else "inside"
        if readings
        else "missing",
        "readings": readings,
    }
