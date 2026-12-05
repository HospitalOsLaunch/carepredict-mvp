"""Conditional flows and censored stays coupled to latent staffing trajectories."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import torch
from numpy.typing import NDArray
from scipy.special import expit  # type: ignore[import-untyped]
from scipy.stats import binom, poisson  # type: ignore[import-untyped]

from . import admission_residual, departures
from .action_flow import ActionFlowPaths
from .calibration import intervals
from .contract import Move, path_tensors, physical
from .model import STEPS, GraphWorld, ModelUnavailable
from .residual_delays import VERSION as DELAY_VERSION
from .resource_dynamics import VERSION as RESOURCE_VERSION
from .resource_graph import VERSION as GRAPH_RESOURCE_VERSION
from .resource_graph import ResourceGraph
from .resource_graph import encode as resource_inputs
from .resource_queue import POLICY, Allocation
from .risk_bounds import bulletin_risk
from .scenario_contract import CleaningPriority, Readout, ScenarioRequest, Stay
from .shift_plan import delayed_transport, review_evidence, shift_evidence
from .turnover import TurnoverPaths

Array = NDArray[np.float64]
# Keep the public helpers used by the existing evaluation scripts.
remaining_quantile = departures.remaining_quantile
stay_forecasts = departures.stay_forecasts
stay_parameters = departures.stay_parameters
ENGINE_REVISION = "plan-departures-v3"


def engine_revision(req: ScenarioRequest) -> str:
    revision = f"{ENGINE_REVISION}+{DELAY_VERSION}" if req.delay_learning else ENGINE_REVISION
    revision = f"{revision}+{POLICY}" if req.shared_resources else revision
    return f"{revision}+{RESOURCE_VERSION}" if req.resource_learning else revision


RESOURCES = ("waiting", "beds", "nursing_backlog")


def check_coefficients(weights: dict[str, Any]) -> None:
    # Validate the shared H4 inputs before caching, so replacing a bad file suffices.
    try:
        if datetime.fromisoformat(weights["available_from"]).utcoffset() is None:
            raise ValueError("Missing time zone")
        for key, size in (("arrivals", 5), ("stay", 4), ("admit", 4), ("work", 7)):
            values = np.asarray(weights[key])
            if values.shape != (size,) or not np.isfinite(values).all():
                raise ValueError(key)
        noise = weights["noise"]
        if not isinstance(noise, (int, float)) or not np.isfinite(noise) or noise < 0:
            raise ValueError("noise")
        json.dumps(weights, allow_nan=False)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ModelUnavailable("Invalid H4 coefficients") from exc


@lru_cache(maxsize=1)
def heads() -> dict[str, Any]:
    result: dict[str, Any] = json.loads(
        Path(__file__).with_name("flow_stay_weights.json").read_text()
    )
    check_coefficients(result)
    return result


def arrivals_design(req: ScenarioRequest) -> tuple[Array, Array]:
    x = []
    rate = []
    for w in req.origin.wards:
        b = req.context[w.id]
        past = np.mean([f.wards[w.id].arrivals for f in req.origin.history[-3:]])
        recent = np.log((past + 0.5) / (0.5 * w.arrivals_per_hour + 0.5))
        x.append(
            [
                [1.0, recent, *vals]
                for vals in zip(
                    b.programmed_activity, b.weather_anomaly, b.gathering_activity, strict=True
                )
            ]
        )
        rate.append(max(0.01, w.arrivals_per_hour / 2))
    return np.swapaxes(np.array(x), 0, 1), np.array(rate)


def expected_arrivals(req: ScenarioRequest, weights: Array) -> Array:
    x, offset = arrivals_design(req)
    return np.asarray(offset * np.exp(np.clip(x @ weights, -5, 5)))


def endpoints(req: ScenarioRequest) -> tuple[float, ...]:
    """Half-hour bridge steps, one fractional remainder at decision, eight future steps."""
    lag = req.origin.lag_minutes
    bridge = tuple(float(v) for v in np.arange(30.0, lag, 30.0))
    if lag:
        bridge += (lag,)
    return bridge + tuple(lag + 30 * (h + 1) for h in range(req.steps))


def initial_state(req: ScenarioRequest) -> Array:
    return np.array(
        [
            [
                getattr(req.origin.history[-1].wards[w.id], k)
                for k in ("waiting", "occupied", "nursing_backlog_minutes")
            ]
            for w in req.origin.wards
        ]
    )


def latent_path(model: GraphWorld, req: ScenarioRequest, moves: tuple[Move, ...]) -> Array:
    x, ends = path_tensors(req.origin, moves, endpoints(req))
    with torch.inference_mode():
        beds = torch.tensor([[w.beds for w in req.origin.wards]])
        return physical(model(*x, ends), beds)[0].numpy().astype(float)


def available_staff(req: ScenarioRequest, moves: tuple[Move, ...]) -> Array:
    names = {w.id: i for i, w in enumerate(req.origin.wards)}
    stop = np.asarray(endpoints(req))
    start = np.r_[0.0, stop[:-1]]
    staff = np.tile([w.nurses for w in req.origin.wards], (len(stop), 1))
    lag = req.origin.lag_minutes
    windows = req.origin.inherited_windows() + [
        (m.source, m.target, lag + m.start_min, lag + m.end_min, m.fte) for m in moves
    ]
    for source, target, lo, hi, fte in windows:
        minutes = np.maximum(0.0, np.minimum(stop, hi) - np.maximum(start, lo))
        net = fte * minutes / (stop - start)
        staff[:, names[source]] -= net
        staff[:, names[target]] += net
    return staff


def transfer_features(staff: Array, work: Array, beds: Array, latent: Array) -> Array:
    ones = np.ones_like(work, dtype=float)
    return np.stack(
        np.broadcast_arrays(ones, staff * 4 / beds, work / (30 * beds), latent / (30 * beds)),
        axis=-1,
    )


def work_features(
    prev: Array, occ: Array, queue: Array, admit: Array, staff: Array, beds: Array, latent: Array
) -> Array:
    return np.stack(
        np.broadcast_arrays(
            np.ones_like(prev),
            prev / beds,
            occ / beds,
            queue / beds,
            admit / beds,
            staff / beds,
            latent / beds,
        ),
        axis=-1,
    )


def readout_features(base: Array, trajectory: Array, beds: Array, mode: Readout) -> Array:
    """The last legacy predictor is neural care. Normalize stock predictions per bed."""
    if mode == "no_latent":
        return base[..., :-1]
    if mode == "work_only":
        return base
    stocks = np.broadcast_to(trajectory[..., :2] / beds[:, None], (*base.shape[:-1], 2))
    return np.concatenate((base, stocks), axis=-1)


def effective_readout(req: ScenarioRequest, weights: dict[str, Any]) -> Readout | None:
    if req.flow_readout is not None:
        key = (
            "action_flow"
            if req.flow_readout in {"action_state", "action_observed"}
            else "turnover_readouts"
        )
        if req.flow_readout not in weights.get(key, {}):
            raise ValueError("Prepare the fitted flow readouts with --prepare-cockpit")
        return req.flow_readout
    if req.bed_turnover is not None and "turnover_readouts" in weights:
        return "work_only"
    return None


def validate_scenario_heads(req: ScenarioRequest, weights: dict[str, Any]) -> Readout | None:
    if req.origin.at < datetime.fromisoformat(weights["available_from"]):
        raise ValueError("Origin precedes the contextual model calibration")
    return effective_readout(req, weights)


def _flow_latent(
    req: ScenarioRequest, model: GraphWorld, moves: tuple[Move, ...], mode: Readout | None
) -> Array:
    if mode in {"no_latent", "action_observed"}:
        return np.zeros((len(endpoints(req)), len(req.origin.wards), 3))
    return latent_path(model, req, moves)


@dataclass(frozen=True)
class ScenarioTape:
    inflow: Array
    census: departures.CensusDraws
    admit: Array
    exit: Array
    noise: Array


def common_tape(req: ScenarioRequest, weights: dict[str, Any]) -> ScenarioTape:
    rng = np.random.default_rng(req.seed)
    n = req.samples
    u = len(req.origin.wards)
    stop = np.asarray(endpoints(req))
    steps = len(stop)
    rates = expected_arrivals(req, np.asarray(weights["arrivals"]))
    future_steps = req.steps
    bridge_steps = steps - future_steps
    # Preserve the calibrated H4 draw order, including one lifetime per stay.
    # Extending the horizon adds a separate tail to the same sampled future.
    future_arrival_u = rng.random((STEPS, n, u))
    extra = future_steps - STEPS
    tail = np.random.default_rng([req.seed, 917])
    if extra:
        future_arrival_u = np.concatenate((future_arrival_u, tail.random((extra, n, u))))
    arrival_u = future_arrival_u
    if bridge_steps:
        # No retrospective bulletin is in the public contract. Keep the local
        # historical arrival rate and recent observed demand; standardized
        # external and programmed-activity anomalies are neutral over the gap.
        design, offset = arrivals_design(req)
        neutral = offset * np.exp(
            np.clip(design[0, :, :2] @ np.asarray(weights["arrivals"])[:2], -5, 5)
        )
        dt = np.diff(stop[:bridge_steps], prepend=0.0)
        rates = np.concatenate((dt[:, None] / 30 * neutral, rates))
        gap_arrival = np.random.default_rng([req.seed, 1]).random((bridge_steps, n, u))
        arrival_u = np.concatenate((gap_arrival, future_arrival_u))
    inbound = poisson.ppf(arrival_u.clip(1e-12, 1 - 1e-12), rates[:, None, :])
    census = departures.draw_census(req, np.asarray(weights["stay"]), stop, rng)
    # Preserve the synchronous future draws exactly for every receipt lag. Gap
    # draws have separate streams. A fractional cell appearing at a 30-minute
    # boundary must not reshuffle subsequent admissions, exits, or work noise.
    future_admit = rng.random((STEPS, n, u))
    future_exit = rng.random((STEPS, STEPS, n, u))
    future_noise = rng.normal(size=(STEPS, n, u))
    if extra:
        future_admit = np.concatenate((future_admit, tail.random((extra, n, u))))
        extended_exit = np.zeros((future_steps, future_steps, n, u))
        extended_exit[:STEPS, :STEPS] = future_exit
        extended_exit[STEPS:] = tail.random((extra, future_steps, n, u))
        future_exit = extended_exit
        future_noise = np.concatenate((future_noise, tail.normal(size=(extra, n, u))))
    if not bridge_steps:
        return ScenarioTape(inbound, census, future_admit, future_exit, future_noise)

    shape = (bridge_steps, n, u)
    admit = np.concatenate((np.random.default_rng([req.seed, 2]).random(shape), future_admit))
    noise = np.concatenate((np.random.default_rng([req.seed, 3]).normal(size=shape), future_noise))
    cohort_exit = np.zeros((steps, steps, n, u))
    cohort_exit[bridge_steps:, bridge_steps:] = future_exit
    # Stream per exit interval; column j is the jth earlier physical cohort.
    # Extending the bridge leaves all draws for previously existing cohorts intact.
    for h in range(bridge_steps):
        cohort_exit[h, :h] = np.random.default_rng([req.seed, 4, h]).random((h, n, u))
    for h in range(future_steps):
        cohort_exit[bridge_steps + h, :bridge_steps] = np.random.default_rng(
            [req.seed, 5, h]
        ).random(shape)
    return ScenarioTape(inbound, census, admit, cohort_exit, noise)


def simulate(
    req: ScenarioRequest,
    model: GraphWorld,
    moves: tuple[Move, ...],
    weights: dict[str, Any],
    tape: ScenarioTape,
    cleaning_priority: CleaningPriority | None = None,
    departure_offer_ids: tuple[str, ...] = (),
    *,
    latent: Array | None = None,
    allocation: Allocation | None = None,
    priority_reference: tuple[Array, Array] | None = None,
    correction: admission_residual.SiteCorrection | None = None,
) -> Array:
    """Samples by half-hour, scenario, unit, then queue/occupied/work/arrivals/admitted/exited."""
    inflow, admit_u, exit_u, noise = tape.inflow, tape.admit, tape.exit, tape.noise
    old_exits = tape.census.by_unit(req, departure_offer_ids, allocation)
    beds = np.array([w.beds for w in req.origin.wards])
    staff = available_staff(req, moves)
    mode = effective_readout(req, weights)
    recurrent = mode in {"action_state", "action_observed"}
    static_mode = "no_latent" if recurrent else mode
    flow = weights["turnover_readouts"][static_mode] if static_mode else weights
    if latent is None:
        latent = _flow_latent(req, model, moves, mode)
    now = [req.origin.history[-1].wards[w.id] for w in req.origin.wards]
    n = req.samples
    action_flow = ActionFlowPaths(weights["action_flow"][mode], n, len(beds)) if recurrent else None
    cleaning = (
        TurnoverPaths(
            req.bed_turnover,
            tuple(w.id for w in req.origin.wards),
            n,
            cleaning_priority,
            req.origin.lag_minutes,
            law=tape.census.delays.laws.get("cleaning") if tape.census.delays else None,
            seed=req.seed,
        )
        if req.bed_turnover is not None
        else None
    )
    q, occ, work = [
        np.tile([getattr(r, k) for r in now], (n, 1))
        for k in ("waiting", "occupied", "nursing_backlog_minutes")
    ]
    output = []
    cohorts = np.empty_like(inflow)
    scale, shape = stay_parameters(None, np.asarray(weights["stay"]))
    stop = np.asarray(endpoints(req))
    start = np.r_[0.0, stop[:-1]]
    correction_paths = None
    if correction is not None:
        correction.validate(req, model, weights)
        if correction.scale:
            correction_paths = admission_residual.Paths(req, correction)
    changed = np.zeros(n, dtype=bool)
    if priority_reference is not None and (mode != "full_state" or cleaning is None):
        raise ValueError("Priority conditioning requires full-state turnover")
    for h, span in enumerate(stop - start):
        fraction = span / 30
        exits = old_exits[h].copy()
        if h:
            # Each earlier admission cohort has its own age and common random draws.
            ages = (start[h] - stop[:h]) / 60
            hazards = -np.expm1(-(((ages + span / 60) / scale) ** shape - (ages / scale) ** shape))
            left = binom.ppf(
                np.clip(exit_u[h, :h], 1e-12, 1 - 1e-12), cohorts[:h], hazards[:, None, None]
            )
            cohorts[:h] -= left
            exits += left.sum(axis=0)
        occ = occ - exits
        q = q + inflow[h]
        blocked = cleaning.advance(stop[h], exits) if cleaning is not None else 0
        feasible = np.minimum(beds - occ - blocked, q)
        current = latent[h]
        if priority_reference is not None:
            # Same staff and innovations. Until the first physical difference
            # in this draw, priority alone cannot change admissions or workload.
            # Read only exits and cleaning already determined at this step.
            reference_path, reference_latent = priority_reference
            changed |= np.any(exits != reference_path[h, :, :, 5], axis=1)
            changed |= np.any(blocked != reference_path[h, :, :, 6], axis=1)
            current = np.where(changed[:, None, None], current, reference_latent[h])
        xf = transfer_features(staff[h], work, beds, current[..., 2])
        if static_mode:
            xf = readout_features(xf, current, beds, static_mode)
        logit = xf @ np.asarray(flow["admit"])
        if correction_paths is not None:
            assert isinstance(blocked, np.ndarray)
            logit = logit + correction_paths.step(
                admission_residual.inputs(beds, staff[h], q, occ, work, inflow[h], exits, blocked)
            )
        work_adjustment: Array | float = 0.0
        if action_flow is not None:
            logit_delta, work_adjustment = action_flow.step(
                q, occ, work, staff[h], blocked, inflow[h], exits, beds, latent[h], fraction
            )
            logit = logit + logit_delta
        p = expit(logit) if fraction == 1 else -np.expm1(-fraction * np.logaddexp(0, logit))
        admitted = binom.ppf(np.clip(admit_u[h], 1e-12, 1 - 1e-12), feasible, p)
        cohorts[h] = admitted
        occ += admitted
        q -= admitted
        # For the fractional bridge cell interpolate the learned half-hour drift
        # in expectation, with noise scaled by sqrt(dt/30). Full cells use the
        # original update exactly. This interpolation has no sub-slot calibration.
        xw = work_features(work, occ, q, admitted / fraction, staff[h], beds, current[..., 2])
        if static_mode:
            xw = readout_features(xw, current, beds, static_mode)
        target = beds * (xw @ np.asarray(flow["work"]))
        if action_flow is not None:
            target = target + 30 * beds * work_adjustment
        drift = target if fraction == 1 else work + fraction * (target - work)
        work = np.maximum(0, drift + np.sqrt(fraction) * noise[h] * flow["noise"])
        channels = [q, occ, work, inflow[h], admitted, exits]
        if isinstance(blocked, np.ndarray):
            channels.extend((blocked, beds - occ - blocked))
        output.append(np.stack(channels, axis=-1))
    return np.stack(output)


def events(req: ScenarioRequest, path: Array) -> NDArray[np.bool_]:
    limits = np.array(
        [
            [t.queue_patients, t.occupied_fraction * w.beds, t.outstanding_nursing_minutes]
            for w in req.origin.wards
            for t in [req.thresholds[w.id]]
        ]
    )
    return path[..., :3] >= limits


def first_incident(
    req: ScenarioRequest, path: Array, initial: Array | None = None
) -> tuple[Array, float]:
    """First rising cell relative to each sampled state at the actual decision."""
    above = events(req, path)
    if initial is None:
        initial = initial_state(req)
    previous = np.broadcast_to(events(req, initial), (1, *above.shape[1:]))
    onsets = above & ~np.concatenate((previous, above[:-1]), axis=0)
    any_event = onsets.any(axis=(2, 3))
    first = onsets & ((any_event.cumsum(axis=0) == 1) & any_event)[:, :, None, None]
    total = first.sum(axis=(0, 2, 3))
    mass = (first / np.maximum(total, 1)[None, :, None, None]).mean(axis=1)
    return mass, float(np.mean(total == 0))


def wait_by_unit(req: ScenarioRequest, path: Array, initial: Array | None = None) -> Array:
    """Trapezoidal patient-minutes over the decision horizon, per paired future and ward."""
    initial_queue = (initial_state(req) if initial is None else initial)[..., 0]
    queue = path[..., 0]
    return np.asarray(30 * queue.sum(axis=0) + 15 * (initial_queue - queue[-1]))


def cost(req: ScenarioRequest, path: Array, initial: Array | None = None) -> Array:
    return np.asarray(wait_by_unit(req, path, initial).sum(axis=-1))


def unit_wait_effects(
    req: ScenarioRequest,
    delta: Array,
    *,
    risk_comparisons: int | None = None,
    same_plan: bool = False,
) -> dict[str, dict[str, Any]]:
    """Only the read-only comparison opts into simultaneous risk diagnostics."""
    if risk_comparisons is not None and (
        delta.shape != (req.samples, len(req.origin.wards))
        or not np.isfinite(delta).all()
        or (same_plan and np.any(delta != 0))
    ):
        raise ValueError("Invalid paired comparison draws")
    effects: dict[str, dict[str, Any]] = {}
    for i, ward in enumerate(req.origin.wards):
        limits = req.thresholds[ward.id]
        samples = delta[:, i]
        mean = float(samples.mean())
        count = int(np.count_nonzero(samples > limits.max_added_wait_patient_minutes))
        exceedance = count / len(samples)
        mean_above = mean > limits.max_added_wait_patient_minutes
        effects[ward.id] = {
            "expected_added_patient_minutes": mean,
            "probability_worse": float((samples > 0).mean()),
            "probability_above_limit": exceedance,
            "requires_review": mean_above or exceedance > limits.max_wait_exceedance_probability,
        }
        if risk_comparisons is not None:
            effects[ward.id]["risk"] = bulletin_risk(
                count,
                len(samples),
                comparisons=risk_comparisons,
                tolerance=limits.max_wait_exceedance_probability,
                same_plan=same_plan,
                mean_above_limit=mean_above,
            )
    return effects


def _wait_effects(req: ScenarioRequest, delta: Array) -> dict[str, Any]:
    net = delta.sum(axis=-1)
    effects = unit_wait_effects(req, delta)
    return {
        "gain_vs_no_op": float(-net.mean()),
        "probability_worse": float((net > 0).mean()),
        "unit_wait_effects": effects,
        "requires_unit_review": any(e["requires_review"] for e in effects.values()),
    }


def _verify_wait_effects(run: dict[str, Any], audit: ScenarioRequest, delta: Array) -> None:
    net = delta.sum(axis=-1)
    gains = -net
    lower = float(gains.mean() - 1.645 * gains.std(ddof=1) / np.sqrt(len(gains)))
    effects = unit_wait_effects(audit, delta)
    run["verification"] = {
        "gain_lower_95": lower,
        "seed": audit.seed,
        "samples": audit.samples,
        "unit_wait_effects": effects,
        "gain_vs_no_op": -float(net.mean()),
    }
    run["benefit_unconfirmed"] = lower <= 0 or (
        audit.shift_plan is not None and run["gain_vs_no_op"] <= 0
    )
    run["requires_unit_review"] |= any(e["requires_review"] for e in effects.values())


def _shift_wait_delta(
    req: ScenarioRequest,
    model: GraphWorld,
    weights: dict[str, Any],
    tape: ScenarioTape,
    latent: Array,
) -> Array:
    plan = req.shift_plan
    assert plan is not None
    reference = plan.priority(plan.planned_unit_id, req.origin.at) if plan.planned_unit_id else None
    alternative = plan.priority(plan.alternative_unit_id, req.origin.at)
    held = simulate(req, model, (), weights, tape, reference, latent=latent)
    changed = simulate(req, model, (), weights, tape, alternative, latent=latent)
    bridge = len(held) - req.steps
    initial = held[bridge - 1, :, :, :3] if bridge else initial_state(req)
    return wait_by_unit(req, changed[bridge:], initial) - wait_by_unit(req, held[bridge:], initial)


def _review_verified_shift(
    req: ScenarioRequest,
    model: GraphWorld,
    weights: dict[str, Any],
    latent: Array,
    change: dict[str, Any],
    tape: ScenarioTape,
    audit: ScenarioRequest,
    check_tape: ScenarioTape,
) -> dict[str, Any]:
    nominal = shift_evidence(change)
    delayed = delayed_transport(req)
    if delayed is None:
        return review_evidence(req, nominal, None, req.origin.at)
    # Once a downstream bed dominates transport, or both slots fall beyond H4,
    # the two conditions produce identical physical departures.
    end = req.origin.at + timedelta(hours=req.horizon_hours)
    same_openings = all(
        min(before.opens_at(), end) == min(after.opens_at(), end)
        for before, after in zip(req.departure_bookings, delayed.departure_bookings, strict=True)
    )
    if same_openings:
        return review_evidence(req, nominal, nominal, req.origin.at)
    # Score only the contrasts used by the decision, under the same two independent tapes.
    trial = _wait_effects(delayed, _shift_wait_delta(delayed, model, weights, tape, latent))
    delayed_audit = delayed.model_copy(update={"seed": audit.seed})
    _verify_wait_effects(
        trial, delayed_audit, _shift_wait_delta(delayed_audit, model, weights, check_tape, latent)
    )
    return review_evidence(req, nominal, shift_evidence(trial), req.origin.at)


def select_plans(executable: list[dict[str, Any]]) -> tuple[str, str | None]:
    """Choose the best automatic option and, separately, a better option needing arbitration."""
    if not executable:
        return "no_op", None

    # no_op is first, always within the unit limits and executable until the horizon ends.
    def wait(plan: dict[str, Any]) -> float:
        return float(plan["expected_wait_patient_minutes"])

    selected = min(
        (
            p
            for p in executable
            if not p["requires_unit_review"] and not p.get("benefit_unconfirmed")
        ),
        key=wait,
    )
    best = min(executable, key=wait)
    review_id = str(best["id"]) if wait(best) < wait(selected) else None
    return str(selected["id"]), review_id


def propose(req: ScenarioRequest, baseline: Array) -> list[tuple[str, tuple[Move, ...]]]:
    """Construct two decision windows from baseline queue and nursing demand per staffed bed."""
    wards = req.origin.wards
    ids = {w.id: i for i, w in enumerate(wards)}
    beds = np.array([w.beds for w in wards])
    pressure = (baseline[..., 0] + baseline[..., 2] / 30) / beds
    choices: list[tuple[str, tuple[Move, ...]]] = []
    best_windows = []
    for k, start in enumerate(range(0, req.horizon_hours * 60, 120)):
        end = start + 120
        score = pressure[start // 30 : end // 30].mean(axis=(0, 1))
        ranked = sorted(
            req.origin.edges,
            key=lambda e: (-float(score[ids[e.target]] - score[ids[e.source]]), e.source, e.target),
        )
        best = None
        for edge in ranked:
            if score[ids[edge.target]] <= score[ids[edge.source]]:
                break
            options = []
            for dose in (0.5, 1.0):
                m = Move(
                    source=edge.source,
                    target=edge.target,
                    fte=dose,
                    start_min=float(start),
                    end_min=float(end),
                )
                try:
                    req.check_plan((m,))
                except ValueError:
                    continue
                options.append(m)
            if options:
                choices.extend((f"auto-{k}-{m.fte}", (m,)) for m in options)
                best = options[-1]
                break
        best_windows.append(best)
    if all(m is not None for m in best_windows):
        sequence = tuple(m for m in best_windows if m is not None)
        req.check_plan(sequence)
        choices.append(("auto-sequence", sequence))
    return choices


def explore(
    req: ScenarioRequest,
    model: GraphWorld,
    version: int,
    weights: dict[str, Any] | None = None,
    *,
    next_action_minute: float | None = None,
    residuals: list[Array] | None = None,
    resource_graph: ResourceGraph | None = None,
    correction: admission_residual.SiteCorrection | None = None,
) -> dict[str, Any]:
    if correction is not None:
        if weights is None or resource_graph is not None or residuals is not None:
            raise ValueError("Use an isolated paired admission correction")
        correction.validate(req, model, weights)
    # Historical errors have no resource-graph identity. Even an identical
    # set of physical readouts cannot establish calibration compatibility.
    if resource_graph is not None and residuals is not None:
        raise ValueError("Resource graph requires scenario draws without external residuals")
    if resource_graph is not None and (
        resource_graph.base is not model
        or weights is None
        or not resource_graph.matches(weights)
        or not req.shared_resources
        or req.flow_readout != "full_state"
    ):
        raise ValueError(
            "Resource graph requires its paired model and explicit shared full-state replay"
        )
    weights = heads() if weights is None else weights
    mode = validate_scenario_heads(req, weights)
    tape = common_tape(req, weights)
    shift = req.shift_plan
    # Ordinary graph paths depend only on nursing moves. The experimental
    # graph must branch on cleaning and dispatch as well. Its logits are
    # diagnostics only and are never passed to the physical allocator.
    paths: dict[tuple[Move, ...], Array] = {}
    diagnostics: dict[str, Any] = {}

    def path_for(
        moves: tuple[Move, ...],
        pid: str | None = "no_op",
        cleaning: CleaningPriority | None = None,
        dispatch: str | None = None,
    ) -> Array:
        if resource_graph is not None:
            inputs = resource_inputs(req, moves, cleaning, dispatch)
            with torch.inference_mode():
                stocks, logits = resource_graph(inputs)
                beds = torch.tensor([[w.beds for w in req.origin.wards]])
                forecast = physical(stocks, beds)[0].numpy().astype(float)
                if pid is not None:
                    diagnostics[pid] = {
                        "ward_expectations": forecast.tolist(),
                        "auxiliary_none_usable_transport_smr": logits[0].sigmoid().tolist(),
                    }
            return forecast
        if moves not in paths:
            paths[moves] = _flow_latent(req, model, moves, mode)
        return paths[moves]

    latent = path_for(())
    reference = (
        shift.priority(shift.planned_unit_id, req.origin.at)
        if shift and shift.planned_unit_id
        else None
    )
    shared = tape.census.dispatch(req, ())
    baseline = simulate(
        req,
        model,
        (),
        weights,
        tape,
        reference,
        latent=latent,
        allocation=shared,
        correction=correction,
    )
    neutral: dict[tuple[Move, ...], tuple[Array, Array]] = {(): (baseline, latent)}
    bridge = len(baseline) - req.steps
    observed = initial_state(req)
    initial = (
        baseline[bridge - 1, :, :, :3]
        if bridge
        else np.broadcast_to(observed, (req.samples, *observed.shape))
    )
    times = [
        (req.origin.at + timedelta(minutes=30 * (h + 1))).isoformat() for h in range(req.steps)
    ]
    estimated = [
        {
            "at": (req.origin.observed_at + timedelta(minutes=minute)).isoformat(),
            "mean": rows.mean(axis=0).tolist(),
            "risks": events(req, rows).mean(axis=0).tolist(),
            "examples": rows[:3].tolist(),
        }
        for minute, rows in zip(endpoints(req)[:bridge], baseline[:bridge], strict=True)
    ]
    declared = [(p.id, p.moves_at(req.origin.at)) for p in req.plans]
    cleaning_actions = {p.id: p.cleaning_at(req.origin.at) for p in req.plans}
    offers = {o.id: o for b in req.departure_bookings for o in b.offers}
    by_id = {s.id: s for s in req.stays}
    offer_stays: dict[str, Stay] = {
        o.id: by_id[b.stay_id] for b in req.departure_bookings for o in b.offers
    }
    departure_actions = {p.id: p.departure_offer_ids for p in req.plans}
    declared = [
        (
            pid,
            None
            if any(offers[k].accept_at < req.origin.at for k in departure_actions[pid])
            else moves,
        )
        for pid, moves in declared
    ]
    active = [(pid, moves) for pid, moves in declared if moves is not None]
    if shift:
        cleaning_actions["no_op"] = reference
        cleaning_actions["shift-change"] = shift.priority(shift.alternative_unit_id, req.origin.at)
        active.append(("shift-change", ()))
    automatic = propose(req, baseline[bridge:]) if req.generate_plans else []
    if automatic and next_action_minute is not None and 0 < next_action_minute <= 30:
        # Permit a feasible start at the next clock slot when a calculated H0
        # start has passed by delivery. Keep absolute planned end times.
        seen = {moves for _, moves in active} | {moves for _, moves in automatic}
        deferred = []
        for pid, moves in automatic:
            if not any(m.start_min == 0 for m in moves):
                continue
            shifted = tuple(
                m.model_copy(update={"start_min": next_action_minute}) if m.start_min == 0 else m
                for m in moves
            )
            if shifted in seen:
                continue
            req.check_plan(shifted)
            seen.add(shifted)
            deferred.append((f"{pid}-next-slot", shifted))
        automatic.extend(deferred)
    if req.bed_turnover is not None and req.generate_plans:
        # Include the two wards with the most bed-minutes blocked in the reference.
        # Bound the menu independently of the number of beds and units.
        burden = baseline[bridge:, :, :, 6].mean(axis=(0, 1))
        order = sorted(range(len(burden)), key=lambda i: (-burden[i], req.origin.wards[i].id))
        for i in order[:2]:
            if burden[i] <= 0:
                continue
            unit = req.origin.wards[i].id
            for start in dict.fromkeys(
                (0.0, next_action_minute if next_action_minute is not None else 30.0)
            ):
                pid = f"auto-clean-{i}-{start:g}"
                generated_priority = CleaningPriority(
                    unit_id=unit, start_min=start, end_min=start + 120
                )
                if any(
                    not moves and cleaning_actions.get(name) == generated_priority
                    for name, moves in active
                ):
                    continue
                cleaning_actions[pid] = generated_priority
                automatic.append((pid, ()))
    if req.generate_plans and req.planning_policy == "verified_short_actions":
        # Preserve full-length alternatives. Offer shorter, feasible commitments at
        # decision boundaries and mid-window; a bounded menu keeps latency predictable.
        short: list[tuple[str, tuple[Move, ...]]] = []
        for pid, moves in automatic:
            if len(moves) == 1 and moves[0].fte == 0.5 and not pid.endswith("-next-slot"):
                move = moves[0]
                for offset in (30, 60):
                    start = move.start_min + offset
                    shorter = move.model_copy(update={"start_min": start, "end_min": start + 30})
                    req.check_plan((shorter,))
                    short.append((f"{pid}-short-{offset}", (shorter,)))
            priority = cleaning_actions.get(pid)
            if priority and priority.start_min > 0:
                for duration in (30, 60):
                    name = f"{pid}-short-{duration}"
                    cleaning_actions[name] = priority.model_copy(
                        update={"end_min": priority.start_min + duration}
                    )
                    short.append((name, ()))
        automatic.extend(short)
    if req.generate_plans:
        horizon_end = req.origin.at + timedelta(hours=req.horizon_hours)
        offered = sorted(
            (
                o
                for o in offers.values()
                if req.origin.at <= o.accept_at < horizon_end and o.slot_at < horizon_end
            ),
            key=lambda o: (o.slot_at, o.id),
        )
        for i, offer in enumerate(offered[:4]):
            if (offer.id,) in departure_actions.values():
                continue
            pid = f"auto-departure-{i}"
            departure_actions[pid] = (offer.id,)
            automatic.append((pid, ()))
    priorities: dict[str, str] = {}
    if req.shared_resources:
        for i, unit in enumerate(req.shared_resources.compare_priorities):
            pid = f"auto-dispatch-{i}"
            priorities[pid] = unit
            automatic.append((pid, ()))
    plans = [("no_op", ()), *active, *automatic]
    # Stable tie break: keep existing commitments first, then plan identifier.
    plans = [plans[0], *sorted(plans[1:])]
    runs = []
    stay_coef = np.asarray(weights["stay"])
    margins = weights.get("interval_margins")
    reference_stays = stay_forecasts(req, stay_coef, margins, draws=tape.census, allocation=shared)
    reference_wait = wait_by_unit(req, baseline[bridge:], initial)
    for pid, moves in plans:
        priority = cleaning_actions.get(pid)
        accepted = departure_actions.get(pid, ())
        affected = {offer_stays[key].id: offer_stays[key] for key in accepted}
        dispatch_priority = priorities.get(pid)
        allocation = shared
        if shared and (dispatch_priority or any(k in shared.exits for k in affected)):
            allocation = tape.census.dispatch(req, accepted, dispatch_priority)
            affected.update({s.id: s for s in req.stays if s.id in shared.exits})
        paired = None
        if resource_graph is not None and (priority or dispatch_priority):
            # Compare priorities at identical staffing, including combined plans.
            if moves not in neutral:
                neutral_latent = path_for(moves, None)
                neutral[moves] = (
                    simulate(
                        req, model, moves, weights, tape, latent=neutral_latent, allocation=shared
                    ),
                    neutral_latent,
                )
            paired = neutral[moves]
        arr = (
            simulate(
                req,
                model,
                moves,
                weights,
                tape,
                priority,
                accepted,
                latent=path_for(moves, pid, priority, dispatch_priority),
                allocation=allocation,
                priority_reference=paired,
                correction=correction,
            )
            if pid != "no_op" and (moves or priority or accepted or dispatch_priority)
            else baseline
        )
        arr = arr[bridge:]
        wait = wait_by_unit(req, arr, initial)
        delta = wait - reference_wait
        risks = events(req, arr).mean(axis=1)
        onset, none = first_incident(req, arr, initial)
        alerts = [
            {
                "unit_id": w.id,
                "resource": name,
                "at": times[h],
                "probability": float(risks[h, i, k]),
            }
            for h in range(req.steps)
            for i, w in enumerate(req.origin.wards)
            for k, name in enumerate(RESOURCES)
            if risks[h, i, k] >= req.alert_probability
        ]
        mean = arr.mean(axis=1)
        cold_width = np.quantile(np.abs(arr[:, :, :, :3] - mean[:, None, :, :3]), 0.9, axis=1)
        bounds = intervals(
            mean[:, :, :3],
            cold_width,
            np.asarray([w.beds for w in req.origin.wards]),
            residuals or [],
        )
        runs.append(
            {
                **bounds,
                "id": pid,
                "moves": [m.model_dump(mode="json") for m in moves],
                "cleaning_priority": priority.model_dump(mode="json") if priority else None,
                **(
                    {"dispatch": allocation.report(req, shared, dispatch_priority)}
                    if allocation and shared
                    else {}
                ),
                # Include indirect changes to other units competing for the same assets.
                "stay_overrides": stay_forecasts(
                    req,
                    stay_coef,
                    margins,
                    accepted=accepted,
                    draws=tape.census,
                    stays=tuple(affected.values()),
                    allocation=allocation,
                )
                if affected
                else [],
                "departure_offers": [
                    {
                        "id": key,
                        "resource": offers[key].resource,
                        "accept_at": offers[key].accept_at.isoformat(),
                        "slot_at": offers[key].slot_at.isoformat(),
                        "stay_id": offer_stays[key].id,
                    }
                    for key in accepted
                ],
                "cleaning_block_probability": (
                    ((arr[..., 0] > 0) & (arr[..., 6] > 0) & (arr[..., 7] == 0))
                    .mean(axis=1)
                    .tolist()
                    if req.bed_turnover
                    else None
                ),
                "expected_wait_patient_minutes": float(wait.sum(axis=-1).mean()),
                **_wait_effects(req, delta),
                "first_incident_mass": onset.tolist(),
                "no_new_incident_probability": none,
                "mean": mean.tolist(),
                "risks": risks.tolist(),
                "alerts": alerts,
                "examples": arr[:, : min(3, req.samples)].transpose(1, 0, 2, 3).tolist(),
            }
        )
    review = None
    if shared:
        candidates = []
    elif shift:
        candidates = [next(run for run in runs if run["id"] == "shift-change")]
    else:
        candidates = [
            run
            for run in runs
            if run["gain_vs_no_op"] > 0
            and not run["requires_unit_review"]
            and (req.planning_policy == "verified_short_actions" or run["departure_offers"])
        ]
    if candidates:
        # A second random tape is independent of proposal and ranking. Reuse it
        # across controls, and use its own propagated decision state in both arms.
        audit_seed = (
            int(np.random.SeedSequence([req.seed, 31661]).generate_state(1)[0]) % 2147483648
        )
        audit = req.model_copy(update={"seed": audit_seed})
        check_tape = common_tape(audit, weights)
        held = simulate(audit, model, (), weights, check_tape, reference, latent=latent)
        initial_check = held[bridge - 1, :, :, :3] if bridge else initial
        check_wait = wait_by_unit(audit, held[bridge:], initial_check)
        controls = dict(plans)
        for run in candidates:
            name = run["id"]
            candidate = simulate(
                audit,
                model,
                controls[name],
                weights,
                check_tape,
                cleaning_actions.get(name),
                departure_actions.get(name, ()),
                latent=path_for(controls[name]),
            )
            delta_check = wait_by_unit(audit, candidate[bridge:], initial_check) - check_wait
            _verify_wait_effects(run, audit, delta_check)
        if shift:
            review = _review_verified_shift(
                req, model, weights, latent, candidates[0], tape, audit, check_tape
            )
    if shared:
        selected, review_id = "no_op", None
    elif review is None:
        selected, review_id = select_plans(runs)
    else:
        selected = "shift-change" if review["status"] == "change_supported" else "no_op"
        review_id = None
    stock = None
    if req.bed_turnover is not None:
        dirty = Counter(j.unit_id for j in req.bed_turnover.jobs)
        stock = {
            w.id: {"unavailable": dirty[w.id], "ready": int(w.beds - observed[i, 1]) - dirty[w.id]}
            for i, w in enumerate(req.origin.wards)
        }
    return {
        "planning_policy": req.planning_policy,
        "interval_source": "local_factual_residuals" if residuals else "scenario_draws",
        "engine_revision": engine_revision(req)
        + ("+" + GRAPH_RESOURCE_VERSION if resource_graph is not None else "")
        + ("+" + admission_residual.VERSION if correction is not None else ""),
        **(
            {
                "experimental_admission_correction": correction.report(),
                "recommendation_status": "comparison_only",
            }
            if correction is not None
            else {}
        ),
        **(
            {
                "experimental_resource_graph": {
                    "topology_only": resource_graph.topology_only,
                    "plans": diagnostics,
                },
                "recommendation_status": "comparison_only",
            }
            if resource_graph is not None
            else {}
        ),
        **({"resource_learning": tape.census.dynamics.report} if tape.census.dynamics else {}),
        **(
            {
                "shared_resources": {
                    "policy": POLICY,
                    "inventory": req.shared_resources.model_dump(mode="json"),
                }
            }
            if req.shared_resources
            else {}
        ),
        **({"delay_learning": tape.census.delays.report} if tape.census.delays else {}),
        "elapsed_candidate_ids": [pid for pid, moves in declared if moves is None],
        "origin": req.origin.at.isoformat(),
        "observed_at": req.origin.observed_at.isoformat(),
        "target_times": times,
        "observed_state": observed.tolist(),
        "observed_bed_availability": stock,
        "decision_state_mean": initial.mean(axis=0).tolist(),
        "decision_state_examples": initial[:3].tolist(),
        "observed_tensions": [
            {
                "unit_id": req.origin.wards[u].id,
                "resource": RESOURCES[k],
                "observed_at": req.origin.observed_at.isoformat(),
                "available_at": req.origin.history[-1].available_at.isoformat(),
            }
            for u, k in np.argwhere(events(req, observed))
        ],
        "retrospective": estimated,
        "bridge_context": "historical_rate_and_recent_arrivals_neutral_anomalies"
        if bridge
        else None,
        "unit_ids": [w.id for w in req.origin.wards],
        "model_version": version,
        "horizon_hours": req.horizon_hours,
        "flow_readout": mode or "legacy_work_only",
        "bed_availability": "clean_after_discharge"
        if req.bed_turnover
        else "immediate_after_discharge",
        "seed": req.seed,
        "samples": req.samples,
        "step_minutes": 30,
        "targets": [
            "waiting",
            "occupied",
            "nursing_backlog_minutes",
            "arrivals",
            "admitted",
            "exited",
            *(["beds_awaiting_cleaning_or_in_progress", "ready_beds"] if req.bed_turnover else []),
        ],
        "risk_resources": RESOURCES,
        "selected_plan": selected,
        "review_plan_id": review_id,
        **({"shift_plan": review} if review is not None else {}),
        "plans": runs,
        "arrival_expectations": expected_arrivals(req, np.asarray(weights["arrivals"])).tolist(),
        "stay_draws": req.samples,
        "stays": reference_stays,
    }
