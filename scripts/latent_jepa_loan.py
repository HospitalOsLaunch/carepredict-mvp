"""Paired H4 loan decisions using the native cockpit scenario pipeline and an external meter."""

from __future__ import annotations

import argparse
import json
import platform
from collections import Counter, defaultdict
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.jepa import HierarchicalWorld
from hospitalos.latent_world.learning import decode_blob, load_net
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    common_tape,
    cost,
    heads,
    initial_state,
    latent_path,
    simulate,
)
from scripts.evaluate_latent_world import stats
from scripts.latent_flow_benchmark import make_requests, meter
from scripts.latent_jepa_training import VARIANTS

SITES = range(700, 716)
ORIGINS = 12
FLOOR, SIMPLE_MARGIN = 2.0, 0.25
EXTRA_MINUTES, PREDICTED_RISK_CAP, TEST_RISK_CAP = 15.0, 0.20, 0.05
KEEP = "no_op"
MAIN = "main_guarded"


def loan_menu(base: ScenarioRequest) -> ScenarioRequest:
    thresholds = {
        uid: t.model_copy(update={"minimum_nurses": FLOOR}) for uid, t in base.thresholds.items()
    }
    req = base.model_copy(update={"thresholds": thresholds, "plans": (), "generate_plans": False})
    plans = []
    for pid, start in (("loan-now", 0.0), ("loan-plus-30", 30.0)):
        move = Move(source="U0", target="U1", start_min=start, end_min=start + 120, fte=1.0)
        try:
            req.check_plan((move,))
        except ValueError as exc:
            if "below its declared minimum staffing" not in str(exc):
                raise
            continue
        plans.append(Candidate(id=pid, moves=(move,), reference_at=req.origin.at))
    return ScenarioRequest.model_validate({**req.model_dump(), "plans": tuple(plans)})


def staffing_intervals(req: ScenarioRequest, moves: tuple[Move, ...]) -> tuple[Array, Array, Array]:
    """Audit exact staffing changes, including inherited commitments on quarter-hour boundaries."""
    inherited = req.origin.decision_commitments()
    cuts = sorted({0.0, 240.0, *(t for m in inherited + moves for t in (m.start_min, m.end_min))})
    starts = np.asarray(cuts[:-1])
    wards = req.origin.wards
    ids = {w.id: i for i, w in enumerate(wards)}
    capacity = np.tile([w.nurses for w in wards], (len(starts), 1))
    states = []
    for changes in (inherited, moves):
        for change in changes:
            active = (starts >= change.start_min) & (starts < change.end_min)
            capacity[active, ids[change.source]] -= change.fte
            capacity[active, ids[change.target]] += change.fte
        states.append(capacity.copy())
    return starts, states[0], states[1]


def margin_choice(req: ScenarioRequest) -> str:
    observed = initial_state(req)
    beds = np.array([w.beds for w in req.origin.wards])
    pressure = (observed[:, 0] + observed[:, 2] / 30) / beds
    if pressure[1] > pressure[0]:
        for plan in req.plans:
            move = plan.moves[0]
            starts, _, staffing = staffing_intervals(req, plan.moves)
            active = (starts >= move.start_min) & (starts < move.end_min)
            if np.min(staffing[active, 0]) >= req.thresholds["U0"].minimum_nurses + SIMPLE_MARGIN:
                return plan.id
    return KEEP


@dataclass
class Outcome:
    receiver_wait: Array
    donor_peak: Array
    network_wait: Array


def consequences(req: ScenarioRequest, paths: Array) -> Outcome:
    # paths [half-hour, scenario, unit, variable]. Unit order is fixed and checked in the study.
    queue = paths[:, :, 1, 0]
    initial_queue = req.origin.history[-1].wards["U1"].waiting
    return Outcome(
        30 * queue.sum(0) + 15 * (initial_queue - queue[-1]),
        paths[:, :, 0, 2].max(0),
        cost(req, paths),
    )


def guarded_choice(predicted: dict[str, Outcome]) -> str:
    base = predicted[KEEP].donor_peak
    eligible = [
        pid
        for pid, p in predicted.items()
        if (p.donor_peak - base > EXTRA_MINUTES).mean() <= PREDICTED_RISK_CAP
    ]
    # The insertion order starts with KEEP, identical forecasts prefer to preserve the roster.
    return min(eligible, key=lambda pid: float(predicted[pid].receiver_wait.mean()))


def load_models(directory: Path) -> dict[str, tuple[GraphWorld, dict[str, Any]]]:
    checkpoint = Path(learning.__file__).with_name("synthetic_initial.pt")
    baseline = load_net(decode_blob(checkpoint.read_bytes())["weights"])
    models: dict[str, tuple[GraphWorld, dict[str, Any]]] = {MAIN: (baseline, heads())}
    for name, (_, messages, commitments) in VARIANTS.items():
        artifact = torch.load(directory / f"{name}.pt", weights_only=True, map_location="cpu")
        if artifact["variant"] != name:
            raise ValueError(f"Incorrect weights for {name}")
        challenger = HierarchicalWorld(messages=messages, commitments=commitments)
        challenger.load_state_dict(artifact["weights"])
        models[name] = (challenger.eval(), json.loads(artifact["heads_json"]))
    return models


def trajectory_errors(predicted: Array, observed: Array) -> dict[str, float]:
    absolute = np.abs(predicted - observed)
    return {
        "receiver_queue_mae_patients": float(absolute[:, 1, 0].mean()),
        "donor_backlog_mae_minutes": float(absolute[:, 0, 2].mean()),
    }


def effect_errors(
    predicted: dict[str, Outcome], actual: dict[str, Outcome]
) -> list[dict[str, float]]:
    rows = []
    for pid, p in predicted.items():
        if pid == KEEP:
            continue
        wait = p.receiver_wait - predicted[KEEP].receiver_wait
        peak = p.donor_peak - predicted[KEEP].donor_peak
        truth_wait = float((actual[pid].receiver_wait - actual[KEEP].receiver_wait).item())
        truth_peak = float((actual[pid].donor_peak - actual[KEEP].donor_peak).item())
        rows.append(
            {
                "receiver_action_contrast_mae_patient_minutes": abs(
                    float(wait.mean()) - truth_wait
                ),
                "donor_action_contrast_mae_minutes": abs(float(peak.mean()) - truth_peak),
                "donor_harm_brier": (
                    float((peak > EXTRA_MINUTES).mean()) - int(truth_peak > EXTRA_MINUTES)
                )
                ** 2,
            }
        )
    return rows


def average(rows: list[dict[str, float]]) -> dict[str, float]:
    return {key: float(np.mean([row[key] for row in rows])) for key in rows[0]} if rows else {}


def score_site(site: int, directory: Path) -> dict[str, Any]:
    torch.set_num_threads(1)
    models = load_models(directory)
    policies: dict[str, list[dict[str, float]]] = defaultdict(list)
    forecasts: dict[str, list[dict[str, float]]] = defaultdict(list)
    direct: dict[str, list[dict[str, float]]] = defaultdict(list)
    effects: dict[str, list[dict[str, float]]] = defaultdict(list)
    choices: dict[str, Counter[str]] = defaultdict(Counter)
    population: Counter[str] = Counter()
    for i, base in enumerate(make_requests(site, ORIGINS, stream=731, nodes=2)):
        req = loan_menu(base)
        assert [w.id for w in req.origin.wards] == ["U0", "U1"] and req.origin.lag_minutes == 0
        menu = {KEEP: (), **{p.id: p.moves for p in req.plans}}
        population.update(
            origins=1,
            inherited=int(bool(req.origin.commitments)),
            eligible_arms=len(req.plans),
            any_loan_feasible=int(bool(req.plans)),
            excluded_arms=2 - len(req.plans),
        )
        # The physical counter and its random stream are independent of every forecasting call.
        paths = {
            pid: meter(req, moves, seed=9_700_000 + 100 * site + i)[0]
            for pid, moves in menu.items()
        }
        actual = {pid: consequences(req, y[:, None]) for pid, y in paths.items()}
        origin = initial_state(req)
        persistence = np.broadcast_to(origin, paths[KEEP][:, :, :3].shape)
        forecasts["persistence"].append(trajectory_errors(persistence, paths[KEEP][:, :, :3]))
        frozen = consequences(req, persistence[:, None])
        effects["persistence"].extend(effect_errors(dict.fromkeys(menu, frozen), actual))
        selected = {"keep": KEEP, "margin": margin_choice(req)}
        for name, (model, weights) in models.items():
            # Post-primary diagnostic of the three physical readouts before the common flow layer.
            direct[name].append(
                trajectory_errors(latent_path(model, req, ()), paths[KEEP][:, :, :3])
            )
            tape = common_tape(req, weights)
            outcomes = {}
            for pid, moves in menu.items():
                trajectory = simulate(req, model, moves, weights, tape)
                outcomes[pid] = consequences(req, trajectory)
                if pid == KEEP:
                    forecasts[name].append(
                        trajectory_errors(trajectory.mean(1)[:, :, :3], paths[KEEP][:, :, :3])
                    )
            effects[name].extend(effect_errors(outcomes, actual))
            selected[name] = guarded_choice(outcomes)
            if name == MAIN:
                selected["main_native"] = min(
                    outcomes, key=lambda pid: float(outcomes[pid].network_wait.mean())
                )
        floors = np.array([req.thresholds[w.id].minimum_nurses for w in req.origin.wards])
        violations = {}
        for plan_id, moves in menu.items():
            _, before, after = staffing_intervals(req, moves)
            violations[plan_id] = bool(np.any(after + 1e-9 < np.minimum(before, floors)))
        for name, pid in selected.items():
            req.check_plan(menu[pid])
            p, ref = actual[pid], actual[KEEP]
            peak_change = float((p.donor_peak - ref.donor_peak).item())
            choices[name][pid] += 1
            policies[name].append(
                {
                    "receiver_gain_patient_minutes": float(
                        (ref.receiver_wait - p.receiver_wait).item()
                    ),
                    "donor_extra_peak_minutes": peak_change,
                    "donor_harm_per_origin": float(peak_change > EXTRA_MINUTES),
                    "network_gain_patient_minutes": float(
                        (ref.network_wait - p.network_wait).item()
                    ),
                    "loan_rate": float(pid != KEEP),
                    "floor_breach_per_origin": float(violations[pid]),
                    "different_choice_from_main_guarded": float(pid != selected[MAIN]),
                    # In this closed pair, network wait equals receiver wait plus donor wait.
                    "donor_extra_wait_patient_minutes": float(
                        (
                            (p.network_wait - p.receiver_wait)
                            - (ref.network_wait - ref.receiver_wait)
                        ).item()
                    ),
                }
            )
    return {
        "site": site,
        "population": dict(population),
        "forecasts": {name: average(rows) for name, rows in forecasts.items()},
        "direct": {name: average(rows) for name, rows in direct.items()},
        "action_contrasts": {name: average(rows) for name, rows in effects.items()},
        "policies": {name: average(rows) for name, rows in policies.items()},
        "choices": {name: dict(values) for name, values in choices.items()},
    }


def site_intervals(rows: list[dict[str, Any]], group: str) -> dict[str, Any]:
    names = rows[0][group]
    result: dict[str, Any] = {}
    for name in names:
        eligible = [r[group][name] for r in rows if r[group].get(name)]
        if eligible:
            result[name] = {key: stats([r[key] for r in eligible]) for key in eligible[0]}
            result[name]["evaluated_sites"] = len(eligible)
    return result


def paired(
    rows: list[dict[str, Any]], group: str, name: str, ref: str, metric: str
) -> dict[str, Any]:
    return stats(
        [
            r[group][name][metric] - r[group][ref][metric]
            for r in rows
            if metric in r[group][name] and metric in r[group][ref]
        ]
    )


def summarize(sites: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(sites)
    population: Counter[str] = Counter()
    for r in rows:
        population.update(r["population"])
    forecast = site_intervals(rows, "forecasts")
    errors = site_intervals(rows, "action_contrasts")
    policies = site_intervals(rows, "policies")
    for name, values in policies.items():
        counts: Counter[str] = Counter()
        for r in rows:
            counts.update(r["choices"][name])
        n = counts.total()
        loans = n - counts[KEEP]
        harms = round(values["donor_harm_per_origin"]["mean"] * n)
        breaches = round(values["floor_breach_per_origin"]["mean"] * n)
        values.update(
            choices=dict(counts),
            loans=loans,
            donor_harms=harms,
            donor_harm_per_loan=harms / loans if loans else None,
            additional_staff_floor_breaches=breaches,
            additional_staff_floor_breaches_per_origin=breaches / n,
            additional_staff_floor_breaches_per_loan=breaches / loans if loans else None,
        )
    gains = {
        name: {
            ref: paired(rows, "policies", name, ref, "receiver_gain_patient_minutes")
            for ref in (MAIN, "margin", "main_native", "keep")
        }
        for name in VARIANTS
    }
    gate = {}
    for name in VARIANTS:
        gain_pass = all(gains[name][reference]["ci95"][0] > 0 for reference in (MAIN, "margin"))
        risk_pass = policies[name]["donor_harm_per_origin"]["ci95"][1] <= TEST_RISK_CAP
        gate[name] = {
            "positive_paired_gain_both": gain_pass,
            "upper_donor_risk_at_most_5pct": risk_pass,
            "pass": gain_pass and risk_pass,
        }
    primary_errors = {}
    for group, metrics in (("forecasts", forecast), ("action_contrasts", errors)):
        primary_errors[group] = {
            metric: paired(rows, group, "jepa", MAIN, metric)
            for metric in metrics["jepa"]
            if metric != "evaluated_sites"
        }
    return {
        "scope": "synthetic H4; no hospital shifts or executed loans",
        "main_revision": "36c1f6abde7d29a3294e212bc403d3606ee952cf",
        "population": dict(population),
        "sites": len(rows),
        "versions": {
            "python": platform.python_version(),
            "torch": str(torch.__version__),
            "numpy": np.__version__,
            "scipy": version("scipy"),
        },
        "donor_event": "peak outstanding care is >15 minutes above the matched no-new-loan peak",
        "population_weighting": (
            "equal-weight sites; 12 origins per site; contrasts on eligible loan arms within sites"
        ),
        "intervals": "pointwise paired 95% percentile bootstrap of sites; 3000 resamples",
        "forecasts_no_new_loan": forecast,
        "action_contrasts": errors,
        "policies": policies,
        "paired_receiver_gain": gains,
        "paired_primary_minus_main_errors": primary_errors,
        "post_primary_direct_no_loan": {
            "physical_readouts": site_intervals(rows, "direct"),
            "jepa_minus_main": {
                key: paired(rows, "direct", "jepa", MAIN, key) for key in rows[0]["direct"]["jepa"]
            },
        },
        "gates": gate,
        "verdict": "GO_SYNTHETIC" if gate["jepa"]["pass"] else "NO_GO",
        "site_results": rows,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--models-dir", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--workers", type=int, default=1)
    args = p.parse_args()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        result = summarize(pool.map(partial(score_site, directory=args.models_dir), SITES))
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(result["verdict"], result["population"], flush=True)


if __name__ == "__main__":
    main()
