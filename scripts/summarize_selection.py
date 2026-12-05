"""Site-paired evaluation of ranking, reliability and selective review."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from scripts.adaptive_replay import HORIZONS, REFERENCE, freeze, read
from scripts.selection_data import STRESS, TEST, TICKS, split
from scripts.selection_gate import ARMS
from scripts.selection_risk import RISKS, anchor
from scripts.selection_snapshots import sha

Row = dict[str, Any]
MEASURES = (
    "regret",
    "effect_mae",
    "worst_unit",
    "screen_regret",
    "screen_gain",
    "cal_brier_p_worse",
    "cal_brier_p_success",
    "cal_total_score",
)


def paired(values: list[float]) -> Row:
    a = np.asarray(values, dtype=float)
    if not len(a) or not np.isfinite(a).all():
        raise ValueError("Missing paired sites")
    ix = np.random.default_rng(513).integers(len(a), size=(10000, len(a)))
    return {
        "difference": float(a.mean()),
        "site_bootstrap95": np.percentile(a[ix].mean(1), [2.5, 97.5]).tolist(),
        "lower_sites": int((a < 0).sum()),
        "higher_sites": int((a > 0).sum()),
        "tied_sites": int((a == 0).sum()),
    }


def reliability(blocks: list[Row], arm: str, field: str, tag: str) -> Row:
    # Each decision has unit weight regardless of the number of plans or wards.
    hist = np.zeros((10, 3))
    for b in blocks:
        x = np.asarray(b["arms"][arm][tag][field])[1:].ravel()
        y = np.asarray(b["control"][field])[1:].ravel()
        for p, q in zip(x, y, strict=True):
            hist[min(9, int(10 * p))] += np.array([1, p, q]) / len(x)
    return {
        "ece": float(np.abs(hist[:, 1] - hist[:, 2]).sum() / len(blocks)),
        "bins": [
            {
                "lower": i / 10,
                "weight": float(w / len(blocks)),
                "forecast": float(x / w) if w else None,
                "observed": float(y / w) if w else None,
            }
            for i, (w, x, y) in enumerate(hist)
        ],
    }


def screen(rows: list[Row]) -> Row:
    retained = [r for r in rows if not r["calibrated"]["abstain"]]

    def mean(k: str) -> float | None:
        return float(np.mean([r["metrics"][k] for r in retained])) if retained else None

    return {
        "n": len(rows),
        "kept": len(retained),
        "rate": len(retained) / len(rows),
        "success": mean("top_success"),
        "loss60": mean("top_loss60"),
        "predicted_success": mean("top_forecast_success"),
        "predicted_loss60": mean("top_forecast_loss60"),
        "flagged_rate": mean("review_flag"),
        "coverage_after_screen": mean("cal_total_coverage"),
        "reasons": dict(Counter(reason for r in rows for reason in r["calibrated"]["reasons"])),
    }


def summarize_group(rows: list[Row], h: str) -> Row:
    sites = sorted({r["site"] for r in rows})
    blocks = [r["horizons"][h] for r in rows]
    per_site: dict[str, dict[int, dict[str, float]]] = {}
    arms: Row = {}
    for arm in ARMS:
        by_site = {
            s: {r["tick"]: r["horizons"][h]["arms"][arm] for r in rows if r["site"] == s}
            for s in sites
        }
        observations = [b["arms"][arm] for b in blocks]
        keys = observations[0]["metrics"]
        per_site[arm] = {
            s: {k: float(np.mean([v["metrics"][k] for v in by_site[s].values()])) for k in keys}
            for s in sites
        }
        means = {k: float(np.mean([v[k] for v in per_site[arm].values()])) for k in keys}
        anchors = {}
        for outcome in ("total", "gain"):
            for tag in ("raw", "cal"):
                key = outcome if tag == "cal" else "raw_" + outcome
                anchors[key] = float(
                    np.mean(
                        [by_site[s][anchor(s)]["metrics"][f"{tag}_{outcome}_first"] for s in sites]
                    )
                )
            anchors["simultaneous_" + outcome] = float(
                np.mean(
                    [
                        all(v["metrics"][f"joint_{outcome}_first"] for v in by_site[s].values())
                        for s in sites
                    ]
                )
            )
        cal_diffs = {
            k: paired([v["cal_" + k] - v["raw_" + k] for v in per_site[arm].values()])
            for k in (
                "total_score",
                "total_coverage",
                "gain_score",
                "gain_coverage",
                *("brier_" + r for r in RISKS),
            )
        }
        weights = np.asarray([r["weights"] for r in observations])
        arms[arm] = {
            "means": means,
            "screen": screen(observations),
            "anchors": anchors,
            "mean_weights": weights.mean(0).tolist(),
            "largest_weight_count": np.bincount(weights.argmax(1), minlength=3).tolist(),
            "cal_minus_raw": cal_diffs,
            "reliability": {
                k: {tag: reliability(blocks, arm, k, tag) for tag in ("forecast", "calibrated")}
                for k in RISKS
            },
            "max_unit_loss": max(r["metrics"]["worst_unit"] for r in observations),
            "site_regret": {str(s): v["regret"] for s, v in per_site[arm].items()},
        }
    contrasts = {}
    for arm in ARMS:
        diffs: Row = {
            k: paired([per_site["adaptive"][s][k] - per_site[arm][s][k] for s in sites])
            for k in MEASURES
        }
        pairs = [(b["arms"]["adaptive"], b["arms"][arm]) for b in blocks]
        diffs["choices"] = {
            "different": sum(u["forecast"]["choice"] != v["forecast"]["choice"] for u, v in pairs),
            "improved": sum(u["metrics"]["regret"] < v["metrics"]["regret"] for u, v in pairs),
            "worsened": sum(u["metrics"]["regret"] > v["metrics"]["regret"] for u, v in pairs),
        }
        contrasts[arm] = diffs
    return {
        "sites": len(sites),
        "decisions": len(rows),
        "reference": REFERENCE[h],
        "arms": arms,
        "contrasts": contrasts,
        "unstable_best": float(np.mean([b["control"]["unstable_best"] for b in blocks])),
    }


def checks(group: Row) -> dict[str, bool]:
    a = group["arms"]["adaptive"]
    m = a["means"]
    s = a["screen"]
    ref = group["reference"]
    baseline = group["arms"][ref]["means"]["regret"]
    return {
        "ranking": baseline > 0
        and m["regret"] <= 0.95 * baseline
        and group["contrasts"][ref]["regret"]["site_bootstrap95"][1] < 0,
        "total_interval": 0.75 <= m["cal_total_coverage"] <= 0.90
        and m["cal_total_score"] <= m["raw_total_score"],
        "local_brier": m["cal_brier_p_worse"] <= m["raw_brier_p_worse"],
        "review": s["rate"] >= 0.10
        and s["success"] is not None
        and s["success"] >= 0.65
        and s["loss60"] <= 0.20,
    }


def summarize(path: Path) -> Row:
    data = read(path)
    rows = data["rows"]
    if (
        data["scope"] != "synthetic_development"
        or sorted((r["site"], r["tick"]) for r in rows)
        != [(s, t) for s in (*TEST, *STRESS) for t in TICKS]
        or any(r["cohort"] != split(r["site"]) for r in rows)
    ):
        raise ValueError("Require all distinct evaluation cases")
    results = {
        group: {h: summarize_group([r for r in rows if r["cohort"] == group], h) for h in HORIZONS}
        for group in ("test", "stress")
    }
    return {
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "scores_sha256": sha(path.read_bytes()),
        "bootstrap": {"unit": "site", "draws": 10000, "seed": 513},
        "checks": {h: checks(results["test"][h]) for h in HORIZONS},
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scores", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    freeze(args.output, summarize(args.scores))
