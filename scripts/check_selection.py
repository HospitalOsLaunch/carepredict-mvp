"""Post-hoc checks on sealed decisions. Never refit or replace a deployed parameter."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.scenarios import Array, wait_by_unit
from scripts import selection_gate as gate
from scripts.adaptive_replay import HORIZONS, freeze, load_selector, read
from scripts.evaluate_latent_resource_graph import short
from scripts.evaluate_selection import cohort, outcomes
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.selection_data import (
    CAL,
    STRESS,
    TEST,
    TICKS,
    batched,
    draw,
    observed,
    probe,
    split,
)
from scripts.selection_risk import MAX_LOSS, MIN_SUCCESS
from scripts.selection_scores import controls_summary, score
from scripts.selection_snapshots import sha
from scripts.summarize_selection import checks, summarize_group

Row = dict[str, Any]
SEED = 1313
REPEATS = 500


def menu_audit(blocks: list[Row]) -> Row:
    """Count missed opportunities. Empirical rates on fresh controls are noisy diagnostics."""

    def eligible(r: Row) -> set[int]:
        return {
            i
            for i, (success, loss) in enumerate(zip(r["p_success"], r["p_loss60"], strict=True))
            if i and success >= MIN_SUCCESS and loss <= MAX_LOSS
        }

    predicted = empirical = both = recovered = retained_pass = 0
    for block in blocks:
        arm = block["arms"]["adaptive"]
        cal = arm["calibrated"]
        a, b = eligible(cal), eligible(block["control"])
        predicted += int(bool(a))
        empirical += int(bool(b))
        both += int(bool(a & b))
        recovered += int(bool(a) and cal["abstain"])
        j = arm["forecast"]["plans"].index(cal["screen_choice"])
        retained_pass += int(j in b)
    return {
        "decisions": len(blocks),
        "any_predicted": predicted,
        "any_empirical": empirical,
        "any_same_plan": both,
        "additional_reviews_if_all_plans_screened": recovered,
        "retained_passing_empirically": retained_pass,
    }


def fresh(rows: list[Row]) -> Row:
    """Use draws 33..96, keeping the original prediction, ranking and review decision."""
    paths = 0
    for row in rows:
        s, t = row["site"], row["tick"]
        req = probe(s, t, observed(s, 0)[:t])
        if sha(req.model_dump_json().encode()) != row["snapshot"]["request_sha256"]:
            raise ValueError("Decision changed")
        x = np.stack([batched(req, s, t, i) for i in range(33, 97)])
        np.testing.assert_array_equal(x[0], draw(req, s, t, 33))
        for j in range(x.shape[1]):
            check_conservation(req, x[:, j].swapaxes(0, 1))
            np.testing.assert_array_equal(x[:, j, ..., 3], x[:, 0, ..., 3])
        paths += len(x) * x.shape[1]
        for h, r in (("H4", short(req)), ("H8", req)):
            block = row["horizons"][h]
            y = np.stack(
                [wait_by_unit(r, p[: r.steps]) for p in x.transpose(1, 2, 0, 3, 4)], axis=1
            )
            block["control"] = controls_summary(y)
            for arm in block["arms"].values():
                arm["metrics"] = score(arm, y, draws=64)
    result: Row = {"paths": paths, "draws": [33, 96]}
    for group in ("test", "stress"):
        result[group] = {}
        for h in HORIZONS:
            g = summarize_group([r for r in rows if r["cohort"] == group], h)
            result[group][h] = {
                "checks": checks(g),
                "menu_audit": menu_audit([r["horizons"][h] for r in rows if r["cohort"] == group]),
                "regret": {a: v["means"]["regret"] for a, v in g["arms"].items()},
                "adaptive": g["arms"]["adaptive"],
                "contrasts": {a: v["regret"] for a, v in g["contrasts"].items()},
            }
    return result


def bounds(f: Row, y: Array) -> tuple[float, float, Array]:
    j = f["plans"].index(f["choice"])
    return f["total_p10"][j], f["total_p90"][j], y[:, j].sum(1)


def vary(cal: list[tuple[float, float, Array]], test: list[tuple[float, float, Array]]) -> Row:
    """Redraw one tick and one future per calibration site. Never choose a preferred draw."""
    scores = np.stack(
        [np.maximum(np.maximum(lo - y, y - hi), 0) / max(hi - lo, 1) for lo, hi, y in cal]
    )
    scores = scores.reshape(len(CAL), len(TICKS) * 32)
    rng = np.random.default_rng(SEED)
    index = rng.integers(scores.shape[1], size=(REPEATS, len(CAL)))
    selected = scores[np.arange(len(CAL)), index]
    expansion = np.sort(selected, axis=1)[:, 19, None]
    cover = []
    loss = []
    for lo, hi, y in test:
        margin = expansion * max(hi - lo, 1)
        left, right = np.maximum(0, lo - margin), hi + margin
        cover.append(((left <= y) & (y <= right)).mean(1))
        loss.append(
            (right - left + 10 * (np.maximum(left - y, 0) + np.maximum(y - right, 0))).mean(1)
        )

    def quantiles(x: Array) -> list[float]:
        return [float(v) for v in np.quantile(x, [0.05, 0.5, 0.95])]

    coverage = np.mean(cover, axis=0)
    return {
        "expansion": quantiles(expansion),
        "coverage": quantiles(coverage),
        "interval_score": quantiles(np.mean(loss, axis=0)),
        "fraction_in_75_90_band": float(np.mean((coverage >= 0.75) & (coverage <= 0.90))),
    }


def anchors(models: Models, data: Path, pools: Path, selector: Row, rows: list[Row]) -> Row:
    cal: dict[str, list[tuple[float, float, Array]]] = {h: [] for h in HORIZONS}
    test: dict[str, list[tuple[float, float, Array]]] = {h: [] for h in HORIZONS}
    for s, t, req, pool in cohort(CAL, models, pools):
        y = outcomes(data, s, t, req)
        for h in HORIZONS:
            v = pool.view(h)
            w = gate.policies(selector["gates"][h], v, cold=pool.info["cold_start"])
            cal[h].append(bounds(v.predict(w["adaptive"]), y[h]))
    for row in rows:
        s, t = row["site"], row["tick"]
        if s not in TEST:
            continue
        y = outcomes(data, s, t, probe(s, t, observed(s, 0)[:t]))
        for h in HORIZONS:
            test[h].append(bounds(row["horizons"][h]["arms"]["adaptive"]["forecast"], y[h]))
    return {
        "seed": SEED,
        "repeats": REPEATS,
        "quantiles": [0.05, 0.50, 0.95],
        **{h: vary(cal[h], test[h]) for h in HORIZONS},
    }


def run(models: Models, data: Path, pools: Path, results: Path, output: Path) -> None:
    selector = load_selector(results / "selector.json", models)
    path = results / "issued.json"
    issued = read(path)
    rows = issued["rows"]
    if (
        sha(dump(selector)) != issued["selector_sha256"]
        or [(r["site"], r["tick"]) for r in rows]
        != [(s, t) for s in (*TEST, *STRESS) for t in TICKS]
        or any(r["cohort"] != split(r["site"]) for r in rows)
    ):
        raise ValueError("Incomplete or changed experiment")
    freeze(
        output,
        {
            "scope": "post_hoc_synthetic_development",
            "issued_sha256": sha(path.read_bytes()),
            "fresh": fresh(rows),
            "anchors": anchors(models, data, pools, selector, rows),
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "data", "pools", "results", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    run(Models.open(args.models), args.data, args.pools, args.results, args.output)
