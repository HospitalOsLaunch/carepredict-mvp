"""Paired H4 and H8 holdout with an independent physical meter of available beds."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch

from hospitalos.latent_world import learning
from hospitalos.latent_world.learning import decode_blob, load_net
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import Candidate, Readout, ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    ScenarioTape,
    common_tape,
    cost,
    heads,
    initial_state,
    simulate,
)
from scripts.latent_bed_turnover_data import TEST_SITES, eight_hours, realized, shifts

MODES = ("legacy", "instant_matched", "no_latent", "work_only", "full_state")
ACTION_MODES = ("work_only", "full_state", "action_observed", "action_state")
ROOT = Path(learning.__file__).parent


@lru_cache(maxsize=1)
def graph() -> GraphWorld:
    return load_net(decode_blob((ROOT / "synthetic_initial.pt").read_bytes())["weights"])


def bed_channels(path: Array, beds: Array) -> tuple[Array, Array]:
    if path.shape[-1] == 6:
        return np.zeros_like(path[..., 1]), beds - path[..., 1]
    return path[..., 6], path[..., 7]


def check_conservation(req: ScenarioRequest, path: Array) -> None:
    check_stocks(np.array([w.beds for w in req.origin.wards]), initial_state(req), path)


def check_stocks(beds: Array, initial: Array, path: Array) -> None:
    blocked, ready = bed_channels(path, beds)
    q, occ = path[..., 0], path[..., 1]
    if not (
        np.isfinite(path).all()
        and np.all(path >= 0)
        and np.all(ready >= 0)
        and np.all(occ + blocked + ready == beds)
        and np.all(q == initial[:, 0] + np.cumsum(path[..., 3] - path[..., 4], axis=0))
        and np.all(occ == initial[:, 1] + np.cumsum(path[..., 4] - path[..., 5], axis=0))
    ):
        raise ValueError("Patient stocks, bed stocks or physical flows are inconsistent")


def forecast(req: ScenarioRequest, mode: str, plan: Candidate | None, tape: ScenarioTape) -> Array:
    # The historical chain can only evaluate the nursing portion of a plan.
    physical = mode not in {"legacy", "instant_matched"}
    readout = "work_only" if mode == "instant_matched" else mode
    r = req.model_copy(
        update={
            "bed_turnover": req.bed_turnover if physical else None,
            "flow_readout": None if mode == "legacy" else cast(Readout, readout),
        }
    )
    # Cleaning controls and the census are always supplied together on the public route.
    p = simulate(
        r,
        graph(),
        plan.moves if plan else (),
        heads(),
        tape,
        plan.cleaning_priority if plan and physical else None,
    )
    check_conservation(req, p)
    return p


def site_score(site: int, *, paired_training: bool = False) -> dict[str, Any]:
    torch.set_num_threads(1)
    metrics: dict[str, list[float]] = defaultdict(list)
    modes = ACTION_MODES if paired_training else MODES
    choices: dict[str, Counter[str]] = {mode: Counter() for mode in modes}
    shift_count = 0
    for i, req in enumerate(shifts(site)):
        shift_count += 1
        plans: list[Candidate | None] = [None, *sorted(req.plans, key=lambda p: p.id)]
        names = [p.id if p else "no_op" for p in plans]
        seed = 60_000_000 + site * 128 + i * 8
        truth = [np.stack([realized(req, p, seed + j) for j in range(4)], axis=1) for p in plans]
        for path in truth:
            check_conservation(req, path)
        real_cost = np.array([cost(req, path).mean() for path in truth])
        truth_ready = truth[0][..., 7]
        beds = np.array([w.beds for w in req.origin.wards])
        tape = common_tape(req, heads())
        picks = {}
        for mode in modes:
            forecasts = [forecast(req, mode, p, tape) for p in plans]
            losses = np.array([cost(req, path).mean() for path in forecasts])
            eligible = [
                j
                for j, p in enumerate(plans)
                if mode not in {"legacy", "instant_matched"}
                or p is None
                or p.cleaning_priority is None
            ]
            k = min(eligible, key=lambda j: losses[j])
            picks[mode] = k
            choices[mode][names[k]] += 1
            ready = bed_channels(forecasts[0], beds)[1]
            metrics[mode + "/ready_mae"].append(
                float(np.abs(ready.mean(1, keepdims=True) - truth_ready).mean())
            )
            metrics[mode + "/queue_mae"].append(
                float(np.abs(forecasts[0][..., 0].mean(1, keepdims=True) - truth[0][..., 0]).mean())
            )
            metrics[mode + "/effect_mae"].append(
                float(np.abs((losses[1:] - losses[0]) - (real_cost[1:] - real_cost[0])).mean())
            )
            metrics[mode + "/chosen_wait_vs_hold"].append(float(real_cost[k] - real_cost[0]))
            metrics[mode + "/regret"].append(float(real_cost[k] - np.min(real_cost)))
        metrics["full_choice_changed"].append(float(picks["full_state"] != picks["work_only"]))
        if paired_training:
            metrics["action_choice_changed"].append(
                float(picks["action_state"] != picks["work_only"])
            )
            metrics["graph_choice_changed"].append(
                float(picks["action_state"] != picks["action_observed"])
            )
            continue
        extended = eight_hours(req)
        future = np.stack([realized(extended, None, seed + j) for j in range(4)], axis=1)
        check_conservation(extended, future)
        h8 = forecast(extended, "work_only", None, common_tape(extended, heads()))[8:]
        assert req.bed_turnover is not None
        dirty = Counter(j.unit_id for j in req.bed_turnover.jobs)
        obs = initial_state(req)
        ready0 = beds - obs[:, 1] - np.array([dirty[w.id] for w in req.origin.wards])
        for j, name, constant in ((0, "queue", obs[:, 0]), (7, "ready", ready0)):
            target = future[8:, :, :, j]
            metrics["h8/" + name].append(
                float(np.abs(h8[..., j].mean(1, keepdims=True) - target).mean())
            )
            metrics["h8/" + name + "_persistence"].append(float(np.abs(constant - target).mean()))
    return {
        "site": site,
        "metrics": {k: float(np.mean(v)) for k, v in metrics.items()},
        "decisions": choices,
        "shifts": shift_count,
    }


def summarize(rows: list[dict[str, Any]], *, paired_training: bool = False) -> dict[str, Any]:
    rng = np.random.default_rng(9155 if paired_training else 8261)
    indices = rng.integers(len(rows), size=(3000, len(rows)))

    def measure(key: str, other: str | None = None) -> dict[str, Any]:
        by_site = np.array(
            [r["metrics"][key] - (r["metrics"][other] if other else 0) for r in rows]
        )
        return {
            "mean": float(by_site.mean()),
            "ci95": np.quantile(by_site[indices].mean(1), [0.025, 0.975]).tolist(),
        }

    metrics = {k: measure(k) for k in rows[0]["metrics"]}
    pairs = {
        "ready_vs_legacy": ("work_only/ready_mae", "legacy/ready_mae"),
        "ready_vs_same_weights_instant": ("work_only/ready_mae", "instant_matched/ready_mae"),
        "effect_full_vs_work": ("full_state/effect_mae", "work_only/effect_mae"),
        "effect_full_vs_no_latent": ("full_state/effect_mae", "no_latent/effect_mae"),
        "chosen_wait_full_vs_work": (
            "full_state/chosen_wait_vs_hold",
            "work_only/chosen_wait_vs_hold",
        ),
        "chosen_wait_work_vs_legacy": (
            "work_only/chosen_wait_vs_hold",
            "legacy/chosen_wait_vs_hold",
        ),
        "h8_ready_vs_persistence": ("h8/ready", "h8/ready_persistence"),
        "h8_queue_vs_persistence": ("h8/queue", "h8/queue_persistence"),
    }
    if paired_training:
        pairs = {
            "effect_graph_vs_mask": ("action_state/effect_mae", "action_observed/effect_mae"),
            "effect_graph_vs_reference": ("action_state/effect_mae", "work_only/effect_mae"),
            "chosen_wait_graph_vs_reference": (
                "action_state/chosen_wait_vs_hold",
                "work_only/chosen_wait_vs_hold",
            ),
            "chosen_wait_graph_vs_mask": (
                "action_state/chosen_wait_vs_hold",
                "action_observed/chosen_wait_vs_hold",
            ),
        }
    diffs = {k: measure(*v) for k, v in pairs.items()}

    def upper(key: str) -> float:
        return float(diffs[key]["ci95"][1])

    gates = (
        {
            "default_action_state": upper("effect_graph_vs_mask") < 0
            and upper("effect_graph_vs_reference") < 0
            and upper("chosen_wait_graph_vs_reference") <= 0,
        }
        if paired_training
        else {
            "bed_turnover": upper("ready_vs_legacy") < 0,
            "default_full_state": upper("effect_full_vs_work") < 0
            and upper("effect_full_vs_no_latent") < 0
            and upper("chosen_wait_full_vs_work") <= 0,
            "h8_exploratory_both_better_than_persistence": upper("h8_ready_vs_persistence") < 0
            and upper("h8_queue_vs_persistence") < 0,
        }
    )
    return {
        "scope": "Independent synthetic evaluation; no hospital outcomes",
        "base_main": "36c1f6abde7d29a3294e212bc403d3606ee952cf",
        "protocol": "aec85f3" if paired_training else "a6d3cd2",
        "sites": len(rows),
        "shifts": sum(r["shifts"] for r in rows),
        "forecast_draws": 32,
        "evaluation_draws": 4,
        "gates": gates,
        "weights_sha256": {
            x: hashlib.sha256((ROOT / x).read_bytes()).hexdigest()
            for x in ("synthetic_initial.pt", "flow_stay_weights.json")
        },
        "metrics": metrics,
        "paired": diffs,
        "decisions": {
            mode: sum((Counter(r["decisions"][mode]) for r in rows), Counter())
            for mode in rows[0]["decisions"]
        },
        "site_rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--paired-training", action="store_true")
    args = parser.parse_args()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        sites = range(2600, 2632) if args.paired_training else TEST_SITES
        report = summarize(
            list(pool.map(partial(site_score, paired_training=args.paired_training), sites)),
            paired_training=args.paired_training,
        )
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(json.dumps(report["gates"]))


if __name__ == "__main__":
    main()
