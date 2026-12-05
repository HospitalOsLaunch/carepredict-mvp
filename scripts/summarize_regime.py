"""Site-paired summaries of MAIN-H4-11. No model fitting or selection."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from scripts.evaluate_latent_regime import (
    ARMS,
    BLOCK,
    CLOCKS,
    HORIZONS,
    PANELS,
    PRIMARY,
    outcome,
    sha,
    world,
)
from scripts.latent_pretraining import dump
from scripts.latent_regime_data import SITES, STEPS

Row = dict[str, Any]
GROUPS = {"switch": PANELS[:2], "stable_off": ("always_off",), "stable_on": ("always_on",)}


def read_sites(folder: Path) -> dict[int, list[Row]]:
    protocol = json.loads((folder / "protocol.json").read_bytes())
    if protocol["sites"] != list(SITES) or protocol["steps"] != STEPS:
        raise ValueError("Incomplete diagnostic cohort")
    sites = {}
    for site in SITES:
        item = json.loads((folder / f"{site}.json").read_bytes())
        days = item["days"]
        if (
            item["site"] != site
            or item["sha256"] != hashlib.sha256(dump(days)).hexdigest()
            or item["key"] != hashlib.sha256(dump([protocol, item["inputs"]])).hexdigest()
            or [d["day"] for d in days] != list(range(STEPS))
        ):
            raise ValueError("Incomplete or damaged chronological record")
        sites[site] = days
    return sites


def active(day: Row, clock: str, panel: str, arm: str) -> bool:
    return bool(day["decisions"][clock][panel]["arms"][arm]["scale"])


def confirmation(states: Sequence[bool], target: bool) -> int | None:
    """One-based decision where the *second* consecutive target state is seen."""
    return next(
        (i + 1 for i in range(1, len(states)) if states[i] == states[i - 1] == target), None
    )


def transitions(days: list[Row], clock: str, panel: str, arm: str) -> list[Row]:
    hits = []
    for i in (BLOCK, 2 * BLOCK):
        target = world(panel, i) == "coupled"
        segment = days[i : i + BLOCK]
        states = [active(d, clock, panel, arm) for d in segment]
        first = next(
            (
                j + 1
                for j, d in enumerate(segment)
                if any(k >= i for k in d["decisions"][clock][panel]["received_days"])
            ),
            None,
        )
        hits.append(
            {
                "direction": "on" if target else "off",
                "correct_before": active(days[i - 1], clock, panel, arm) != target,
                "first_feedback": first,
                "confirmed_from_feedback": confirmation(states[first - 1 :], target)
                if first
                else None,
                "confirmed": confirmation(states, target),
                "wrong_days": sum(v != target for v in states),
                "correct_at_end": states[-1] == target,
            }
        )
    return hits


def detection(rows: list[Row]) -> Row:
    ok = [r["confirmed"] for r in rows if r["confirmed"] is not None]
    earlier = [r for r in rows if r["correct_before"]]
    feedback = [
        r["confirmed_from_feedback"] for r in rows if r["confirmed_from_feedback"] is not None
    ]
    return {
        "feedback_by_three": sum(
            r["first_feedback"] is not None and r["first_feedback"] <= 3 for r in rows
        ),
        "within_four_from_feedback": sum(t <= 4 for t in feedback),
        "full_four_decisions_after_feedback": sum(
            r["first_feedback"] is not None and r["first_feedback"] <= BLOCK - 3 for r in rows
        ),
        "confirmed_from_feedback": len(feedback),
        "median_from_feedback_confirmed_only": float(np.median(feedback)) if feedback else None,
        "transitions": len(rows),
        "confirmed": len(ok),
        "within_four": sum(t <= 4 for t in ok),
        "median_confirmed_only": float(np.median(ok)) if ok else None,
        "already_wrong_before": len(rows) - len(earlier),
        "within_four_if_previously_correct": sum(
            r["confirmed"] is not None and r["confirmed"] <= 4 for r in earlier
        ),
        "before_first_feedback": sum(
            r["confirmed"] is not None
            and (r["first_feedback"] is None or r["confirmed"] < r["first_feedback"])
            for r in rows
        ),
        "mean_wrong_days": float(np.mean([r["wrong_days"] for r in rows])),
        "wrong_at_end": sum(not r["correct_at_end"] for r in rows),
        "feedback_by_four": sum(
            r["first_feedback"] is not None and r["first_feedback"] <= 4 for r in rows
        ),
    }


def sequence(days: list[Row], clock: str, panel: str, arm: str, horizon: str) -> dict[str, float]:
    rows = [outcome(d, clock, panel, arm, horizon) for d in days]
    states = [active(d, clock, panel, arm) for d in days]
    correct = [v == (world(panel, i) == "coupled") for i, v in enumerate(states)]
    worst = [r["metrics"]["worst_unit_change"] for r in rows]

    def mean(key: str) -> float:
        return float(np.mean([r["metrics"][key] for r in rows]))

    return {
        "cumulative_regret": STEPS * mean("regret"),
        "cumulative_split_difference": STEPS * mean("minus_split_comparator"),
        "effect_mae": mean("effect_mae"),
        "wait_change": mean("wait_change"),
        "worst_unit_change": mean("worst_unit_change"),
        "max_unit_change": float(max(worst)),
        "control_review_rate": mean("control_requires_review"),
        "balanced_cumulative_regret": STEPS * mean("balanced_regret"),
        "balanced_worst_unit_change": mean("balanced_worst_unit_change"),
        "balanced_control_review_rate": mean("balanced_control_requires_review"),
        "restricted_cumulative_regret": STEPS * mean("restricted_regret"),
        "restricted_worst_unit_change": mean("restricted_worst_unit_change"),
        "restricted_control_review_rate": mean("restricted_control_requires_review"),
        "restricted_maintenance_rate": sum(r["restricted_choice"] == "no_op" for r in rows) / STEPS,
        "unstable_best_rate": sum(len(set(r["control_best_by_half"])) > 1 for r in rows) / STEPS,
        "active_rate": sum(states) / STEPS,
        "correct_rate": sum(correct) / STEPS,
        "wrong_entries": float(
            sum(not v and (i == 0 or correct[i - 1]) for i, v in enumerate(correct))
        ),
        "state_changes": float(sum(a != b for a, b in zip(states[:-1], states[1:], strict=True))),
    }


def paired(values: list[float]) -> Row:
    x = np.asarray(values)
    ix = np.random.default_rng(511).integers(len(x), size=(10000, len(x)))
    return {
        "difference": float(x.mean()),
        "site_bootstrap95": np.percentile(x[ix].mean(1), [2.5, 97.5]).tolist(),
        "lower_sites": int((x < 0).sum()),
        "higher_sites": int((x > 0).sum()),
    }


def group_summary(
    sites: dict[int, list[Row]], clock: str, panels: tuple[str, ...], horizon: str
) -> Row:
    values: dict[str, dict[str, list[float]]] = {}
    extremes = {}
    for arm in ARMS:
        per_site = [
            [sequence(days, clock, p, arm, horizon) for p in panels] for days in sites.values()
        ]
        extremes[arm] = max(r["max_unit_change"] for pairs in per_site for r in pairs)
        values[arm] = {
            k: [float(np.mean([r[k] for r in pair])) for pair in per_site] for k in per_site[0][0]
        }
    means = {a: {k: float(np.mean(v)) for k, v in row.items()} for a, row in values.items()}
    diffs = {
        a: {
            k: paired([u - v for u, v in zip(values[PRIMARY][k], values[a][k], strict=True)])
            for k in (
                "cumulative_regret",
                "effect_mae",
                "worst_unit_change",
                "balanced_cumulative_regret",
                "balanced_worst_unit_change",
                "restricted_cumulative_regret",
                "correct_rate",
            )
        }
        for a in ARMS
        if a != PRIMARY
    }
    return {
        "means": means,
        "max_unit_change": extremes,
        "primary_minus_reference": diffs,
        "site_cumulative_regret": {
            a: dict(zip(map(str, sites), v["cumulative_regret"], strict=True))
            for a, v in values.items()
        },
    }


def explain(sites: dict[int, list[Row]], clock: str) -> Row:
    """Post-hoc attribution on the same decisions, with no refit or new selection."""
    result: Row = {}
    for group, panels in GROUPS.items():
        for mechanism in ("control", "coupled"):
            counts: Counter[str] = Counter()
            reasons: Counter[str] = Counter()
            changes = []
            for days in sites.values():
                for panel in panels:
                    for day in days:
                        if world(panel, day["day"]) != mechanism:
                            continue
                        state = day["decisions"][clock][panel]["estimates"][PRIMARY]
                        reasons[state["reason"]] += 1
                        a = outcome(day, clock, panel, PRIMARY, "H8")
                        b = outcome(day, clock, panel, "frozen", "H8")
                        change = a["metrics"]["regret"] - b["metrics"]["regret"]
                        changes.append(change)
                        counts["changed_plan"] += int(a["choice"] != b["choice"])
                        counts["improved"] += int(change < 0)
                        counts["worsened"] += int(change > 0)
            if changes:
                result[group + "_" + mechanism] = {
                    "decisions": len(changes),
                    "reasons": dict(reasons),
                    "versus_frozen": dict(counts),
                    "mean_regret_difference_per_shift": float(np.mean(changes)),
                    "cumulative_contribution_per_sequence": sum(changes)
                    / (len(sites) * len(panels)),
                }
    return result


def summarize(folder: Path) -> Row:
    sites = read_sites(folder)
    results: Row = {}
    for clock in CLOCKS:
        changes = {}
        for arm in ARMS:
            rows = [
                r
                for days in sites.values()
                for p in GROUPS["switch"]
                for r in transitions(days, clock, p, arm)
            ]
            changes[arm] = {
                k: detection([r for r in rows if r["direction"] == k]) for k in ("on", "off")
            }
        results[clock] = {
            "transitions": changes,
            "post_hoc_H8": explain(sites, clock),
            **{
                h: {k: group_summary(sites, clock, p, h) for k, p in GROUPS.items()}
                for h in HORIZONS
            },
        }
    primary = results["delayed"]
    metrics = primary["H8"]["switch"]["means"]
    ref, net = metrics["frozen"], metrics[PRIMARY]
    criteria = {
        "regret": ref["cumulative_regret"] > 0
        and net["cumulative_regret"] <= 0.9 * ref["cumulative_regret"],
        "local": net["worst_unit_change"] - ref["worst_unit_change"] <= 5,
        **{
            f"stable_{d}": primary["H8"][f"stable_{d}"]["means"][PRIMARY]["correct_rate"] >= 0.9
            for d in ("on", "off")
        },
        **{
            f"switch_{d}": r["within_four"] >= 0.75 * r["transitions"]
            for d, r in primary["transitions"][PRIMARY].items()
        },
    }
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "protocol_sha256": sha(folder / "protocol.json"),
        "proposed_checks": criteria,
        "bootstrap": {"unit": "site", "draws": 10000, "seed": 511},
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = summarize(args.results)
    with args.output.open("xb") as f:
        f.write(dump(report))
