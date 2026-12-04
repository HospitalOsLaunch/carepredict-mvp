"""MAIN-H4-10 paired development evaluation. Rankings are offline diagnostics only."""

from __future__ import annotations

import argparse
import hashlib
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, unit_wait_effects, wait_by_unit
from scripts.evaluate_latent_resource_graph import ordered, prefix, short
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import dump, source_hashes

PRIMARY = "graph-510"
HORIZONS = ("H4", "H8")
BOOTSTRAPS = 10_000
SEED = 510


def rank(
    req: ScenarioRequest,
    names: list[str],
    predicted: Array,
    realized: Array,
    flagged: list[bool],
) -> dict[str, Any]:
    """Compare policies on identical paired futures, including the cost of unit review.

    The first plan is maintenance. Ties retain the first plan in the original
    menu. Restricted regret still uses the same unrestricted comparator for
    every arm, since the predicted flags themselves depend on the arm.
    """
    if (
        not names
        or names[0] != "no_op"
        or len(names) != len(set(names))
        or len(names) < 2
        or len(flagged) != len(names)
        or predicted.shape != (len(names), len(req.origin.wards))
        or realized.shape != (len(realized), *predicted.shape)
        or len(realized) < 2
        or len(realized) % 2
        or not np.isfinite(predicted).all()
        or not np.isfinite(realized).all()
    ):
        raise ValueError("Require maintenance and paired, finite ward costs in two equal halves")
    allowed = np.asarray([True, *(not flag for flag in flagged[1:])])
    forecast = predicted.sum(axis=1)
    chosen = int(forecast.argmin())
    restricted = int(np.where(allowed, forecast, np.inf).argmin())
    observed = realized.mean(axis=0)
    total = observed.sum(axis=1)
    halves = realized.sum(axis=2).reshape(2, len(realized) // 2, len(names)).mean(axis=1)
    best = halves.argmin(axis=1)
    # The best empirical mean is optimistic. As a sensitivity check, rank on
    # one half and evaluate that comparator on the other, in both directions.
    split_cost = (halves[1, best[0]] + halves[0, best[1]]) / 2
    delta = np.abs((predicted - predicted[0]) - (observed - observed[0]))
    priorities = [j for j, name in enumerate(names) if name.startswith("auto-dispatch-")]
    metrics = {
        "effect_mae": float(delta[1:].mean()),
        "worst_effect_error": float(delta[1:].max()),
        "restriction_cost": float(total[restricted] - total[chosen]),
        "restricted_menu_size": float(allowed.sum()),
    }
    if priorities:
        metrics["priority_effect_mae"] = float(delta[priorities].mean())
    for key, index in (("", chosen), ("restricted_", restricted)):
        diff = realized[:, index] - realized[:, 0]
        ward_change = diff.mean(axis=0)
        would_flag = any(x["requires_review"] for x in unit_wait_effects(req, diff).values())
        metrics.update(
            {
                key + "regret": float(total[index] - total.min()),
                key + "minus_split_comparator": float(total[index] - split_cost),
                key + "wait_change": float(total[index] - total[0]),
                key + "worst_unit_change": float(ward_change.max()),
                key + "harmed_units": float((ward_change > 0).sum()),
                key + "control_requires_review": float(would_flag),
            }
        )
    return {
        "metrics": metrics,
        "plans": names,
        "flagged": flagged,
        "choice": names[chosen],
        "restricted_choice": names[restricted],
        "control_best_by_half": [names[int(i)] for i in best],
        "predicted_by_unit": predicted.tolist(),
        "control_by_unit": observed.tolist(),
    }


def score(
    req: ScenarioRequest, replay: dict[str, Any], paths: Array, signatures: dict[int, bytes]
) -> dict[str, Any]:
    if replay["selected_plan"] != "no_op" or replay["review_plan_id"] is not None:
        raise ValueError("A comparison must not issue a recommendation")
    rows = ordered(req, replay)
    signature = hashlib.sha256(
        dump([replay["stays"], [(r["dispatch"], r["stay_overrides"]) for r in rows]])
    ).digest()
    if signatures.setdefault(req.steps, signature) != signature:
        raise ValueError("A correction changed dispatch or individual stay forecasts")
    for row in rows:
        examples = np.asarray(row["examples"])
        if not len(examples):
            raise ValueError("Missing physical replay examples")
        check_conservation(req, examples.swapaxes(0, 1))
    actual = paths[:, :, : req.steps]
    mean = np.asarray([p["mean"] for p in rows])
    if actual.shape[1:] != mean.shape:
        raise ValueError("Different menus, horizons, wards or channels")
    result = rank(
        req,
        [p["id"] for p in rows],
        np.stack([wait_by_unit(req, path) for path in mean]),
        np.stack(
            [wait_by_unit(req, actual[:, i].swapaxes(0, 1)) for i in range(len(rows))], axis=1
        ),
        [p["requires_unit_review"] for p in rows],
    )
    error = np.abs(actual - mean[None]).mean(axis=(0, 1, 2, 3))
    for key, index in (("queue", 0), ("occupied", 1), ("work", 2), ("ready", 7)):
        result["metrics"][key + "_mae"] = float(error[index])
    return result


def evaluate_site(site: int, *, data: Path, models: Path) -> tuple[int, dict[str, Any]]:
    from scripts.latent_residual_data import DEV, WORLDS, records
    from scripts.latent_residual_fit import adapt, conditional_scores, load

    if site not in DEV:
        raise ValueError("Evaluation uses diagnostic sites only")
    torch.set_num_threads(1)
    bundle = load(models)
    result: dict[str, Any] = {}
    signatures: dict[int, bytes] = {}
    inputs: set[bytes] = set()
    arrival_tapes: set[bytes] = set()
    uncorrected: dict[int, bytes] = {}
    for world in WORLDS:
        # Only earlier maintenance observations enter the local fit.
        policies = adapt(bundle, list(records(data, site, world, history=True)))
        ((req, paths),) = records(data, site, world)
        inputs.add(req.model_dump_json().encode())
        if len(inputs) > 1:
            raise ValueError("World identity must not change decision inputs")
        if req.horizon_hours != 8 or len(paths) != 128:
            raise ValueError("Expected 128 paired H8 control paths")
        arrival_tapes.update(
            hashlib.sha256(tape.tobytes()).digest() for tape in paths[..., 3].swapaxes(0, 1)
        )
        if len(arrival_tapes) != 1:
            raise ValueError("Unpaired exogenous arrivals across plans or worlds")
        for path in paths.swapaxes(0, 1):
            check_conservation(req, path.swapaxes(0, 1))
        brief = short(req)
        result[world] = {key: {} for key in HORIZONS}
        for name, policy in policies.items():
            a, b = policy.replay(brief), policy.replay(req)
            prefix(req, a, b)
            for first, full in zip(ordered(req, a), ordered(req, b), strict=True):
                np.testing.assert_allclose(
                    first["examples"],
                    np.asarray(full["examples"])[:, : brief.steps],
                    rtol=1e-6,
                    atol=1e-6,
                )
            for key, scenario, replay in (("H4", brief, a), ("H8", req, b)):
                if name == "physical" or policy.scale == 0:
                    digest = hashlib.sha256(dump(replay["plans"])).digest()
                    if uncorrected.setdefault(scenario.steps, digest) != digest:
                        raise ValueError("Zero correction must preserve the physical replay")
                row = score(scenario, replay, paths, signatures)
                row["scale"] = float(policy.scale)
                result[world][key][name] = row
        # Conditional scores may use realized states for one-step diagnostics
        # only after all free-running predictions for this world are complete.
        conditional = conditional_scores(policies, req, paths)
        if conditional.keys() != policies.keys():
            raise ValueError("Missing conditional score")
        for name, values in conditional.items():
            result[world]["H8"][name]["metrics"].update(
                {"conditional_" + k: float(v) for k, v in values.items()}
            )
    print("Verified", site, flush=True)
    return site, result


def compare(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Equal site weights. Keep predictions, actions and controls paired within site."""
    names = list(rows[0])
    if PRIMARY not in names or "physical" not in names or any(set(r) != set(names) for r in rows):
        raise ValueError("Incomplete paired comparison")
    keys = list(rows[0][PRIMARY]["metrics"])
    if any(set(arm["metrics"]) != set(keys) for r in rows for arm in r.values()):
        raise ValueError("Inconsistent metrics")
    values = {a: {k: np.asarray([r[a]["metrics"][k] for r in rows]) for k in keys} for a in names}
    ix = np.random.default_rng(SEED).integers(len(rows), size=(BOOTSTRAPS, len(rows)))
    contrasts: dict[str, Any] = {}
    counts: dict[str, Any] = {}
    for a in names:
        counts[a] = {
            "zero_scale_sites": sum(r[a]["scale"] == 0 for r in rows),
            "restriction_changed_choice": sum(
                r[a]["choice"] != r[a]["restricted_choice"] for r in rows
            ),
        }
        for key in ("", "restricted_"):
            worst = values[a][key + "worst_unit_change"]
            counts[a][key + "sites_with_harm"] = int((worst > 0).sum())
            counts[a][key + "max_unit_change"] = float(worst.max())
            counts[a][key + "sites_requiring_review_in_control"] = int(
                values[a][key + "control_requires_review"].sum()
            )
        if a == PRIMARY:
            continue
        contrasts[a] = {
            "changed_choices": sum(r[a]["choice"] != r[PRIMARY]["choice"] for r in rows),
            "changed_restricted_choices": sum(
                r[a]["restricted_choice"] != r[PRIMARY]["restricted_choice"] for r in rows
            ),
        }
        for k in keys:
            diff = values[PRIMARY][k] - values[a][k]
            contrasts[a][k] = {
                "difference": float(diff.mean()),
                "site_bootstrap95": np.percentile(diff[ix].mean(1), [2.5, 97.5]).tolist(),
            }
    return {
        "means": {a: {k: float(v.mean()) for k, v in val.items()} for a, val in values.items()},
        "counts_and_extremes": counts,
        "primary_minus_reference": contrasts,
        "unstable_control_sites": sum(
            len(set(r[PRIMARY]["control_best_by_half"])) > 1 for r in rows
        ),
    }


def evaluate(data: Path, models: Path, workers: int = 1) -> dict[str, Any]:
    from scripts.latent_residual_data import DEV, WORLDS

    if workers < 1:
        raise ValueError("Require at least one worker")
    run = partial(evaluate_site, data=data, models=models)
    if workers == 1:
        rows = dict(map(run, DEV))
    else:
        with ProcessPoolExecutor(max_workers=min(workers, len(DEV))) as pool:
            rows = dict(pool.map(run, DEV))
    sites = {w: {str(i): rows[i][w] for i in DEV} for w in WORLDS}
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "primary": PRIMARY,
        "site_bootstrap": {"draws": BOOTSTRAPS, "seed": SEED},
        "manifest_sha256": hashlib.sha256((models / "manifest.json").read_bytes()).hexdigest(),
        "source_sha256": source_hashes(),
        "sites": sites,
        "summary": {
            w: {h: compare([s[h] for s in sites[w].values()]) for h in HORIZONS} for w in WORLDS
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output already exists")
    report = evaluate(args.data, args.models, args.workers)
    with args.output.open("xb") as f:
        f.write(dump(report))
