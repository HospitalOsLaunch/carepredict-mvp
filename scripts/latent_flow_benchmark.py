"""Independent synthetic patient/ward meter and frozen-split fit for contextual forecasts."""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import torch
from scipy.optimize import minimize  # type: ignore[import-untyped]
from scipy.special import expit, ndtr, ndtri, xlogy  # type: ignore[import-untyped]

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.learning import decode_blob, load_net
from hospitalos.latent_world.scenario_contract import (
    Bulletin,
    Candidate,
    ScenarioRequest,
    Stay,
    Thresholds,
)
from hospitalos.latent_world.scenarios import (
    Array,
    arrivals_design,
    available_staff,
    common_tape,
    cost,
    events,
    expected_arrivals,
    explore,
    latent_path,
    simulate,
    transfer_features,
    work_features,
)
from scripts.evaluate_latent_world import stats
from scripts.latent_ward_stream import START, simulate_site

ROOT = Path(learning.__file__).parent
SHAPE = 0.62


def quantile(planned: bool, complex_: bool, age: float, u: Array) -> Array:
    mu = np.log(24.0) - 0.65 * planned + 0.89 * complex_
    surv = 1.0 if not age else ndtr((mu - np.log(age)) / SHAPE)
    return np.asarray(
        np.maximum(0, np.exp(mu - SHAPE * ndtri(np.clip((1 - u) * surv, 1e-14, 1 - 1e-14))) - age)
    )


def stay_cohort(sites: range, n: int, stream: int) -> tuple[Array, ...]:
    rows: list[tuple[bool, bool, float, bool, float]] = []
    for site in sites:
        rng = np.random.default_rng([site, stream, 607])
        a = rng.random(n) < 0.45
        b = rng.random(n) < 0.28
        t = np.exp(np.log(24.0) - 0.65 * a + 0.89 * b + rng.normal(0, SHAPE, n))
        censor = rng.uniform(12, 105, n)
        rows.extend(zip(a, b, np.minimum(t, censor), t <= censor, t, strict=True))
    return tuple(np.array(rows).T)


def fit_stay(rows: tuple[Array, ...], conditional: bool) -> Array:
    a, b, t, event, _ = rows
    X = np.stack((np.ones_like(t), a * conditional, b * conditional), axis=1)
    logt = np.log(t)

    def loss(v: Array) -> float:
        shape = np.exp(v[3])
        scale = X @ v[:3]
        h = shape * (logt - scale)
        return float(np.mean(np.exp(h) - event * (v[3] + h - logt)))

    result = minimize(
        loss, [3.0, 0.0, 0.0, 0.35], method="L-BFGS-B", bounds=[(1, 6), (-2, 2), (-2, 2), (-2, 2)]
    )
    if not result.success:
        raise RuntimeError(result.message)
    return np.asarray(result.x)


def make_requests(site: int, n: int, stream: int, *, nodes: int = 4) -> list[ScenarioRequest]:
    rng = np.random.default_rng([site, stream, 903])
    batch = simulate_site(site, n, stream=stream, nodes=nodes)
    out = []
    for i in range(n):
        at = START + timedelta(days=site, hours=5 * i)
        o = batch.origin(i, site, at)
        context = {}
        stays = []
        thresholds = {}
        for w in o.wards:
            vars_ = np.clip(rng.normal(0, 0.8, (3, 1)) + rng.normal(0, 0.3, (3, 8)), -2, 2)
            # A scheduled event can start mid-shift. The bulletin is already issued.
            if rng.random() < 0.45:
                vars_[2, rng.integers(2, 7) :] += 1.0
            series = np.clip(vars_, -2.5, 2.5).tolist()
            context[w.id] = Bulletin(
                issued_at=at - timedelta(minutes=20),
                source="synthetic-bulletin",
                programmed_activity=series[0],
                weather_anomaly=series[1],
                gathering_activity=series[2],
            )
            thresholds[w.id] = Thresholds(
                queue_patients=max(4, round(w.beds * 0.30)),
                occupied_fraction=0.92,
                outstanding_nursing_minutes=5.0 * w.beds,
            )
            for j in range(int(o.history[-1].wards[w.id].occupied)):
                age = float(rng.uniform(0.1, 72))
                stays.append(
                    Stay(
                        id=f"{w.id}-S{j}",
                        unit_id=w.id,
                        admitted_at=at - timedelta(hours=age),
                        available_at=at,
                        planned=rng.random() < 0.45,
                        complex_discharge_at_admission=rng.random() < 0.28,
                    )
                )
        # Keep the plan menu feasible and constant across estimators and realized worlds.
        edge = o.edges[int(rng.integers(len(o.edges)))]
        plans = []
        for a, b, dose in (
            (edge.source, edge.target, 0.5),
            (edge.source, edge.target, 1.0),
            (edge.target, edge.source, 1.0),
        ):
            m = Move(source=a, target=b, start_min=0.0, end_min=180.0, fte=dose)
            o.check_moves(o.commitments + (m,))
            plans.append(Candidate(id=f"{a}-{b}-{dose}", moves=(m,)))
        out.append(
            ScenarioRequest(
                origin=o,
                context=context,
                stays=tuple(stays),
                thresholds=thresholds,
                plans=tuple(plans),
                generate_plans=False,
                samples=48,
                seed=site * 1237 + i,
            )
        )
    return out


def meter(
    req: ScenarioRequest,
    moves: tuple[Move, ...],
    seed: int,
    cleaning_census: Callable[[int, Array], Array] | None = None,
    departure_offer_ids: tuple[str, ...] = (),
    *,
    realized_hours: dict[str, float] | None = None,
    admission_offset: Callable[[Array, Array, Array, Array, Array], Array] | None = None,
) -> tuple[Array, Array]:
    """One independent future at half-hour resolution. Every arm consumes the same random tape."""
    from scipy.stats import binom  # type: ignore[import-untyped]

    rng = np.random.default_rng(seed)
    wards = req.origin.wards
    u = len(wards)
    static = np.array([w.beds for w in wards])
    q, occ, work = np.asarray(
        [
            [getattr(req.origin.history[-1].wards[w.id], k) for w in wards]
            for k in ("waiting", "occupied", "nursing_backlog_minutes")
        ]
    )
    xf, rates = arrivals_design(req)
    # Independent process, nonlinear demand, weather forecast error and a site-wide shock.
    weather_error = rng.normal(0, 0.25, (req.steps, 1))
    rate = rates * np.exp(
        0.25 * xf[..., 1]
        + 0.35 * xf[..., 2]
        + 0.27 * (xf[..., 3] + weather_error)
        + 0.49 * xf[..., 4]
        + 0.09 * xf[..., 2] * xf[..., 4]
        + rng.normal(-0.025, 0.22, (req.steps, 1))
    )
    arrivals = rng.poisson(rate)
    old_exit = np.zeros_like(arrivals)
    residual = []
    bookings = {b.stay_id: b for b in req.departure_bookings}
    if realized_hours is not None and (
        set(realized_hours) != set(bookings)
        or departure_offer_ids
        or any(not np.isfinite(t) or t < 0 for t in realized_hours.values())
    ):
        raise ValueError("Require one realized departure per booking and no competing offer")
    for s in req.stays:
        age = (req.origin.at - s.admitted_at).total_seconds() / 3600
        t = float(quantile(s.planned, s.complex_discharge_at_admission, age, rng.random(1))[0])
        if realized_hours is not None and s.id in realized_hours:
            t = realized_hours[s.id]
        elif s.id in bookings:
            b = bookings[s.id]
            if b.pending_slots() or b.shared_slots():
                raise ValueError("This benchmark requires dedicated departure slots")
            transport, downstream = b.earliest()["transport"], b.earliest()["smr"]
            for o in b.offers:
                if o.id in departure_offer_ids:
                    if o.resource == "transport":
                        transport = o.slot_at
                    else:
                        downstream = o.slot_at
            opens = max(req.origin.at, b.ready_at, transport, downstream)
            # Independent meter: bounded service jitter and a common shift delay.
            # Per-stay draws are keyed separately, regardless of the compared action.
            serial = int.from_bytes(s.id.encode(), "little") % (2**32)
            noise_rng = np.random.default_rng([seed, serial, 991])
            delay = b.handoff_median_minutes * noise_rng.uniform(0.5, 1.7)
            t = (opens - req.origin.at).total_seconds() / 3600 + delay / 60
        residual.append(t)
        if t < req.horizon_hours:
            old_exit[int(t * 2), next(j for j, w in enumerate(wards) if w.id == s.unit_id)] += 1
    ua = rng.uniform(1e-9, 1 - 1e-9, (req.steps, u))
    ue = rng.uniform(1e-9, 1 - 1e-9, (req.steps, req.steps, u))
    noise = rng.normal(0, 3, (req.steps, u))
    # Draw all previously admitted cohorts together, using their original
    # independent quantiles and exactly the same half-hour hazards.
    cohorts = np.empty_like(arrivals)
    survival = [0.0] + [ndtr(np.log((j * 0.5) / 24) / SHAPE) for j in range(1, req.steps)]
    hazards = np.asarray(
        [(b - a) / (1 - a) for a, b in zip(survival[:-1], survival[1:], strict=True)]
    )
    out = []
    inherited = req.origin.decision_commitments(req.horizon_hours * 60)
    for h in range(req.steps):
        lo = 30 * h
        hi = lo + 30
        staff = np.array([w.nurses for w in wards])
        for m in inherited + moves:
            amount = m.fte * max(0, min(hi, m.end_min) - max(lo, m.start_min)) / 30
            for k, w in enumerate(wards):
                if w.id == m.source:
                    staff[k] -= amount
                elif w.id == m.target:
                    staff[k] += amount
        exit_ = old_exit[h].copy()
        if h:
            left = binom.ppf(ue[h, :h], cohorts[:h], hazards[:h][::-1, None]).astype(int)
            exit_ += left.sum(axis=0)
            cohorts[:h] -= left
        before = occ.copy()
        blocked = cleaning_census(h, exit_) if cleaning_census is not None else 0
        avail = np.minimum(q + arrivals[h], static - before + exit_ - blocked)
        logit = -1.3 + 1.7 * (staff * 4 / static) - 0.75 * np.tanh(work / (10 * static))
        if admission_offset is not None:
            if not isinstance(blocked, np.ndarray):
                raise ValueError("Admission experiment requires a cleaning census")
            logit += admission_offset(static, staff, blocked, arrivals[h], exit_)
        odds = expit(logit)
        adm = binom.ppf(ua[h], avail, odds)
        cohorts[h] = adm
        occ = before - exit_ + adm
        q = q + arrivals[h] - adm
        work = np.maximum(
            0, 0.72 * work + 1.95 * occ + 3.4 * q + 4.4 * adm - 7.5 * staff + noise[h]
        )
        channels = [q, occ, work, arrivals[h], adm, exit_]
        if isinstance(blocked, np.ndarray):
            channels.extend([blocked, static - occ - blocked])
        out.append(np.stack(channels, axis=1))
    return np.stack(out), np.array(residual)


def regress(X: Array, y: Array, offset: Array, binomial: bool) -> Array:
    def objective(w: Array) -> tuple[float, Array]:
        z = X @ w
        if binomial:
            value = offset * np.logaddexp(0, z) - y * z
            grad = offset * expit(z) - y
        else:
            mu = offset * np.exp(z)
            value = mu - y * z
            grad = mu - y
        return float(value.mean() + 0.0003 * w @ w), X.T @ grad / len(y) + 0.0006 * w

    res = minimize(objective, np.zeros(X.shape[1]), jac=True, method="L-BFGS-B")
    if not res.success:
        raise RuntimeError(res.message)
    return np.asarray(res.x)


def fit(model: Any) -> dict[str, Any]:
    arrival: list[Array] = []
    transfer: list[Array] = []
    care: list[Array] = []
    for site in range(20, 32):
        for j, req in enumerate(make_requests(site, 12, 32)):
            moves = ((), *(p.moves for p in req.plans))[j % 4]
            path, _ = meter(req, moves, seed=43210 + site * 50 + j)
            latent = latent_path(model, req, moves)
            xf, rate = arrivals_design(req)
            staff = available_staff(req, moves)
            beds = np.array([w.beds for w in req.origin.wards])
            prev = np.asarray(
                [
                    [
                        getattr(req.origin.history[-1].wards[w.id], k)
                        for k in ("waiting", "occupied", "nursing_backlog_minutes")
                    ]
                    for w in req.origin.wards
                ]
            )
            for h, row in enumerate(path):
                q, occ, work, ins, adm, exit_ = row.T
                possible = np.minimum(prev[:, 0] + ins, beds - prev[:, 1] + exit_)
                xa = transfer_features(staff[h], prev[:, 2], beds, latent[h, :, 2])
                xw = work_features(prev[:, 2], occ, q, adm, staff[h], beds, latent[h, :, 2])
                arrival.extend(np.column_stack((xf[h], rate, ins)))
                transfer.extend(np.column_stack((xa, possible, adm)))
                care.extend(np.column_stack((xw, work / beds, beds)))
                prev = row[:, :3]
    fa = np.array(arrival)
    ft = np.array(transfer)
    fw = np.array(care)

    short = regress(fa[:, :3], fa[:, -1], fa[:, -2], False)
    work = np.linalg.lstsq(fw[:, :-2], fw[:, -2], rcond=None)[0]
    stays = stay_cohort(range(20, 32), 120, 19)
    return {
        "arrivals": regress(fa[:, :5], fa[:, -1], fa[:, -2], False).tolist(),
        "internal_only": [*short, 0.0, 0.0],
        "admit": regress(ft[:, :4], ft[:, -1], ft[:, -2], True).tolist(),
        "work": work.tolist(),
        "noise": float(np.sqrt(np.mean(((fw[:, :-2] @ work - fw[:, -2]) * fw[:, -1]) ** 2))),
        "stay": fit_stay(stays, True).tolist(),
        "pooled_stay": fit_stay(stays, False).tolist(),
        "censored_training_stays": int(sum(stays[3] == 0)),
        "training_stays": len(stays[0]),
    }


def evaluate(model: Any, w: dict[str, Any]) -> dict[str, Any]:
    from hospitalos.latent_world.scenarios import first_incident, stay_forecasts

    site_rows: dict[str, list[Any]] = defaultdict(list)
    counts: dict[str, int] = defaultdict(int)
    timings = []
    for site in range(180, 192):
        d: dict[str, list[Any]] = defaultdict(list)
        for j, req in enumerate(make_requests(site, 12, 87)):
            tape = common_tape(req, w)
            plans = ((), *(p.moves for p in req.plans))
            preds = []
            truths = []
            for moves in plans:
                preds.append(simulate(req, model, moves, w, tape))
                y, lifetime = meter(req, moves, 1_910_000 + site * 31 + j)
                truths.append(y[:, None])
            y = truths[0]
            pred = preds[0]
            yy = y[:, 0, :, 3]
            X, base = arrivals_design(req)
            for name, mean in (
                ("context", expected_arrivals(req, np.array(w["arrivals"]))),
                ("internal", expected_arrivals(req, np.array(w["internal_only"]))),
                ("usual", np.broadcast_to(base, yy.shape)),
            ):
                d["arrivals_mae_" + name].append(float(abs(mean - yy).mean()))
                d["poisson_score_" + name].append(float((mean - xlogy(yy, mean)).mean()))
            e = events(req, y)[:, 0]
            p = events(req, pred).mean(1)
            start = np.array(
                [
                    [
                        getattr(req.origin.history[-1].wards[wd.id], k)
                        for k in ("waiting", "occupied", "nursing_backlog_minutes")
                    ]
                    for wd in req.origin.wards
                ]
            )
            pers = events(req, start).astype(float)
            d["risk_brier"].append(np.mean((p - e) ** 2, axis=(0, 1)))
            d["persistence_brier"].append(np.mean((pers - e) ** 2, axis=(0, 1)))
            predicted = p >= req.alert_probability
            for k, r in enumerate(("queue", "beds", "care")):
                counts[r + "_tp"] += int((predicted[:, :, k] & e[:, :, k]).sum())
                counts[r + "_fp"] += int((predicted[:, :, k] & ~e[:, :, k]).sum())
                counts[r + "_fn"] += int((~predicted[:, :, k] & e[:, :, k]).sum())
            first, n = first_incident(req, pred)
            actual, none = first_incident(req, y)
            choice = int(np.argmax(np.r_[first.ravel(), n]))
            ca = np.unravel_index(choice, first.shape) if choice < first.size else None
            counts["no_new_incident"] += int(none)
            counts["no_pressure_at_any_slot"] += int(not e.any())
            correct = (ca is not None and actual[ca] > 0) or (ca is None and bool(none))
            counts["correct_first_or_none"] += int(correct)
            if not none:
                counts["correct_first_exact"] += int(correct)
                counts["first_hit_unit"] += int(ca is not None and actual[:, ca[1], :].any())
                counts["first_hit_time"] += int(ca is not None and actual[ca[0]].any())
            losses = np.array([float(cost(req, t).mean()) for t in truths])
            scores = np.array([float(cost(req, p).mean()) for p in preds])
            selected = int(scores.argmin())
            counts["changed"] += int(selected != 0)
            d["regret_selected"].append(losses[selected] - losses.min())
            d["regret_keep"].append(losses[0] - losses.min())
            d["gain_vs_keep"].append(losses[0] - losses[selected])
            counts["worse"] += int(losses[selected] > losses[0])
            counts["stays"] += len(lifetime)
            for mode, coef in (("conditional", w["stay"]), ("pooled", w["pooled_stay"])):
                forecasts = stay_forecasts(req, np.array(coef))
                qs = np.array([v["remaining_p10_p50_p90_hours"] for v in forecasts])
                probs = np.array([v["exit_within_24h"] for v in forecasts])
                d["remaining_mae_" + mode].extend(abs(qs[:, 1] - lifetime))
                d["stay_coverage80_" + mode].extend((qs[:, 0] <= lifetime) & (lifetime <= qs[:, 2]))
                d["exit24_brier_" + mode].extend((probs - (lifetime <= 24)) ** 2)
            counts["origins"] += 1
            if j == 0:
                t = time.perf_counter()
                _ = explore(req, model, 0, w)
                timings.append(time.perf_counter() - t)
        for key, vals in d.items():
            site_rows[key].append(np.mean(vals, axis=0))
    for name in ("risk_brier", "arrivals_mae_context", "remaining_mae_conditional"):
        ref = {
            "risk_brier": "persistence_brier",
            "arrivals_mae_context": "arrivals_mae_internal",
            "remaining_mae_conditional": "remaining_mae_pooled",
        }[name]
        site_rows[name + "_minus_baseline"] = list(
            np.asarray(site_rows[name]) - np.asarray(site_rows[ref])
        )
    # New-admission LOS is a different population from current occupied beds.
    for site in range(180, 192):
        a, b, _, _, y = stay_cohort(range(site, site + 1), 100, 93)
        for name in ("stay", "pooled_stay"):
            c = w[name]
            scale = np.exp(c[0] + a * c[1] + b * c[2])
            median = scale * np.log(2) ** (1 / np.exp(c[3]))
            site_rows["admission_total_mae_" + name].append(float(abs(median - y).mean()))
    return {
        "sites": 12,
        "counts": dict(counts),
        "metrics": {k: stats(vals) for k, vals in site_rows.items()},
        "arrival_score": "Poisson NLL without log-factorial, lower is better",
        "compute_seconds_p50_p95": np.quantile(timings, [0.5, 0.95]).tolist(),
    }


def fit_calibrated_heads(model: Any) -> dict[str, Any]:
    from scripts.latent_flow_followup import calibrate

    weights = fit(model)
    weights["interval_margins"] = calibrate(weights)
    weights["available_from"] = "2026-05-01T00:00:00+00:00"
    return weights


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    model = load_net(decode_blob((ROOT / "synthetic_initial.pt").read_bytes())["weights"])
    from scripts.latent_flow_followup import followup

    weights = fit_calibrated_heads(model)
    args.weights.write_text(json.dumps(weights, indent=2) + "\n")
    res = evaluate(model, weights)
    res["post_primary_checks"] = followup(model, weights)
    args.results.write_text(json.dumps(res, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
