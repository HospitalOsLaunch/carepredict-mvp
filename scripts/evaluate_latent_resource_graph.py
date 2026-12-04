"""Paired development comparison of physical replays with and without resource messages."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.learning import load_net, model_payload
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.resource_graph import ResourceGraph
from hospitalos.latent_world.scenario_contract import Readout, ScenarioRequest
from hospitalos.latent_world.scenarios import Array, explore, wait_by_unit
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import GRAPH, HEADS, dump, load_pair, source_hashes
from scripts.latent_resource_graph_fit import SEEDS, restore
from scripts.latent_resource_training_data import DEV, KINDS, plans, read, request


def short(req: ScenarioRequest) -> ScenarioRequest:
    raw = req.model_dump()
    for b in raw["context"].values():
        for k in ("programmed_activity", "weather_anomaly", "gathering_activity"):
            b[k] = b[k][:8]
    return ScenarioRequest.model_validate({**raw, "horizon_hours": 4})


@dataclass
class Arm:
    base: GraphWorld
    weights: dict[str, Any]
    net: ResourceGraph | None = None
    mode: Readout = "full_state"

    def replay(self, req: ScenarioRequest) -> dict[str, Any]:
        scenario = ScenarioRequest.model_validate({**req.model_dump(), "flow_readout": self.mode})
        result = explore(scenario, self.base, 0, self.weights, resource_graph=self.net)
        if result["selected_plan"] != "no_op" or result["review_plan_id"] is not None:
            raise ValueError("Experimental replays cannot recommend")
        return result


def arms(folder: Path, previous: Path, reference: Path) -> dict[str, Arm]:
    manifest = json.loads((folder / "manifest.json").read_bytes())
    parent = json.loads((previous / "manifest.json").read_bytes())
    if manifest["parent"] != parent["sha256"]:
        raise ValueError("Wrong MAIN-H4-08 parent")
    main = load_net(model_payload((reference / GRAPH).read_bytes())["weights"])
    heads = json.loads((reference / HEADS).read_bytes())
    prior, weights = load_pair(previous)
    result = {
        "main": Arm(main, heads, mode="work_only"),
        "previous": Arm(prior, weights, mode="work_only"),
        "previous_full": Arm(prior, weights),
    }
    for name in manifest["sha256"]:
        result[name] = Arm(*restore(folder, name))
    result["no_latent"] = Arm(result["refit"].base, result["refit"].weights, mode="no_latent")
    return result


def ordered(req: ScenarioRequest, replay: dict[str, Any]) -> list[dict[str, Any]]:
    rows = {p["id"]: p for p in replay["plans"]}
    if len(rows) != len(plans(req)) or len(rows) != len(replay["plans"]):
        raise ValueError("Different action menu")
    return [rows[p.name] for p in plans(req)]


def prefix(req: ScenarioRequest, a: dict[str, Any], b: dict[str, Any]) -> None:
    for x, y in zip(ordered(req, a), ordered(req, b), strict=True):
        np.testing.assert_allclose(x["mean"], y["mean"][:8], rtol=1e-6, atol=1e-6)
        if x["dispatch"]["resource_steps"] != y["dispatch"]["resource_steps"][:8]:
            raise ValueError("Resource paths change when extending the horizon")
        if "experimental_resource_graph" in a:
            u, v = [r["experimental_resource_graph"]["plans"][x["id"]] for r in (a, b)]
            for k in u:
                np.testing.assert_allclose(u[k], v[k][:8], rtol=1e-6, atol=1e-6)


def effects(costs: Array) -> Array:
    return costs - costs[:1]


def score(
    req: ScenarioRequest, replay: dict[str, Any], truth: Array, risk: Array
) -> dict[str, Any]:
    rows = ordered(req, replay)
    mean = np.asarray([p["mean"] for p in rows])
    actual = truth[:, :, : req.steps]
    unavailable = risk[:, :, : req.steps]
    # Evaluate stock predictions against each realization. Estimate policy
    # effects from paired mean differences, with the same outcomes for all arms.
    error = np.abs(mean[None] - actual).mean((0, 1, 2, 3))
    predicted = np.stack([wait_by_unit(req, path) for path in mean])
    realized = np.stack(
        [wait_by_unit(req, np.swapaxes(actual[:, j], 0, 1)) for j in range(len(rows))]
    )
    observed = realized.mean(1)
    delta = np.abs(effects(predicted) - effects(observed))
    chosen = int(predicted.sum(1).argmin())
    total = observed.sum(1)
    # Held-fixed plan versus maintenance on the same draws. Estimated regret
    # uses the best empirical mean and is optimistic about that comparator.
    scores = {
        "effect_mae": float(delta[1:].mean()),
        "priority_effect_mae": float(delta[1:3].mean()),
        "worst_unit_effect_error": float(delta[1:].max()),
        "regret": float(total[chosen] - total.min()),
        "wait_change": float(total[chosen] - total[0]),
        "worst_unit_change": float(effects(observed)[chosen].max()),
        "queue_mae": float(error[0]),
        "occupied_mae": float(error[1]),
        "work_mae": float(error[2]),
        "ready_mae": float(error[7]),
    }
    physical = np.asarray(
        [
            [
                [t["resources"][k]["probability_none_usable"] for k in KINDS]
                for t in p["dispatch"]["resource_steps"]
            ]
            for p in rows
        ]
    )
    probs = {"physical": physical}
    if "experimental_resource_graph" in replay:
        graph = replay["experimental_resource_graph"]["plans"]
        probs["neural"] = np.asarray(
            [graph[p["id"]]["auxiliary_none_usable_transport_smr"] for p in rows]
        )
        direct = np.asarray([graph[p["id"]]["ward_expectations"] for p in rows])
        raw = np.stack([wait_by_unit(req, path) for path in direct])
        scores["direct_priority_effect_mae"] = float(
            np.abs(effects(raw) - effects(observed))[1:3].mean()
        )
    else:
        # Ordinary graph sees identical nursing inputs under either dispatch priority.
        scores["direct_priority_effect_mae"] = float(np.abs(effects(observed)[1:3]).mean())
    for name, prob in probs.items():
        for kind, value in zip(
            KINDS, ((prob[None] - unavailable) ** 2).mean((0, 1, 2)), strict=True
        ):
            scores[name + "_" + kind + "_brier"] = float(value)
    halves = np.split(realized.sum(2), 2, axis=1)
    return {
        "metrics": scores,
        "choice": rows[chosen]["id"],
        "control_best_by_half": [rows[int(v.mean(1).argmin())]["id"] for v in halves],
        "predicted_by_unit": predicted.tolist(),
        "control_by_unit": observed.tolist(),
        "plans": [p["id"] for p in rows],
    }


def compare(rows: list[dict[str, Any]]) -> dict[str, Any]:
    names = list(rows[0])
    values = {
        a: {k: np.asarray([r[a]["metrics"][k] for r in rows]) for k in rows[0][a]["metrics"]}
        for a in names
    }
    means = {a: {k: float(v.mean()) for k, v in metrics.items()} for a, metrics in values.items()}
    primary = "resources-" + str(SEEDS[0])
    ix = np.random.default_rng(409).integers(len(rows), size=(10000, len(rows)))
    differences: dict[str, Any] = {}
    for other in ("main", "previous", "refit", "no_latent", "topology-" + str(SEEDS[0])):
        differences[other] = {}
        for k in (
            "effect_mae",
            "priority_effect_mae",
            "direct_priority_effect_mae",
            "regret",
            "wait_change",
            "worst_unit_change",
            "ready_mae",
            "work_mae",
        ):
            diff = values[primary][k] - values[other][k]
            differences[other][k] = {
                "difference": float(diff.mean()),
                "site_bootstrap95": np.percentile(diff[ix].mean(1), [2.5, 97.5]).tolist(),
            }
        differences[other]["changed_choices"] = sum(
            r[primary]["choice"] != r[other]["choice"] for r in rows
        )
    return {
        "means": means,
        "primary_minus_reference": differences,
        "unstable_control_sites": sum(
            len(set(r["main"]["control_best_by_half"])) > 1 for r in rows
        ),
    }


def evaluate(data: Path, models: Path, previous: Path, reference: Path) -> dict[str, Any]:
    variants = arms(models, previous, reference)
    results: dict[str, dict[str, Any]] = {"H4": {}, "H8": {}}
    for site in DEV:
        long = request(site)
        brief = short(long)
        truth, risk = read(data, site, 0, long)
        for j in range(truth.shape[1]):
            check_conservation(long, np.swapaxes(truth[:, j], 0, 1))
        dispatch: dict[str, bytes] = {}
        for name, arm in variants.items():
            a, b = arm.replay(brief), arm.replay(long)
            prefix(long, a, b)
            for key, req, replay in (("H4", brief, a), ("H8", long, b)):
                # The graph must never modify bookings, priority assignments
                # or their uncertainty. Stay predictions use the same draws.
                signature = dump(
                    [
                        replay["stays"],
                        [(r["dispatch"], r.get("stay_overrides")) for r in ordered(req, replay)],
                    ]
                )
                if dispatch.setdefault(key, signature) != signature:
                    raise ValueError("Physical dispatch or stay forecasts changed across arms")
                results[key].setdefault(str(site), {})[name] = score(req, replay, truth, risk)
        print("Verified", site, flush=True)
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "primary": "resources-" + str(SEEDS[0]),
        "source_sha256": source_hashes(),
        "manifest_sha256": hashlib.sha256((models / "manifest.json").read_bytes()).hexdigest(),
        "reference_sha256": {
            k: hashlib.sha256((reference / k).read_bytes()).hexdigest() for k in (GRAPH, HEADS)
        },
        "sites": results,
        "summary": {k: compare(list(v.values())) for k, v in results.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "previous", "reference", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.data, args.models, args.previous, args.reference)
    with args.output.open("xb") as f:
        f.write(dump(report))
