"""Recalculate decision and reliability checks from the sealed record and paired costs."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from scripts.adaptive_replay import freeze, read
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.selection_pool import digest
from scripts.selection_snapshots import sha
from scripts.shift14_cache import HORIZONS, controls, predictions, request
from scripts.shift14_experiment import verify

Row = dict[str, Any]


def require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def audit(models: Models, cache: Path, results: Path) -> Row:
    cal = read(results / "calibration.json")
    issued = read(results / "issued.json")
    scores = read(results / "scores.json")
    summary = read(results / "summary.json")
    extra = read(results / "sensitivity.json")
    verify(issued, cal, models)
    require(
        scores["issued_sha256"]
        == extra["issued_sha256"]
        == sha((results / "issued.json").read_bytes()),
        "Different decisions",
    )
    require(
        summary["scores_sha256"] == sha((results / "scores.json").read_bytes()), "Different scores"
    )
    counts: Counter[str] = Counter()
    unique: set[str] = set()
    first: dict[int, bytes] = {}
    # Rebuild the aggregate gate inputs without calling the experiment scorer.
    metrics: dict[tuple[str, str, str], list[list[float]]] = {}
    for original, row in zip(issued["rows"], scores["rows"], strict=True):
        s, c, t = row["site"], row["condition"], row["tick"]
        stripped = {
            **row,
            "horizons": {
                h: {k: v for k, v in b.items() if k not in ("control", "metrics")}
                for h, b in row["horizons"].items()
            },
        }
        require(dump(original) == dump(stripped), "Scoring changed a forecast")
        if t == 4:
            value = dump({**original, "condition": "paired"})
            require(first.setdefault(s, value) == value, "Condition visible before the change")
        req = request(s, t, c)
        arrays = predictions(cache, req, models)
        require(digest(row["snapshot"], arrays) == row["forecast_sha256"], "Changed physical paths")
        unique.add(row["snapshot"]["request_sha256"])
        m = row["monitor"]
        hold = m["drift"] or m["stale"] or m["insufficient"]
        require(
            m["withhold"] == hold and row["selected_plan"] == "no_op", "Unsafe hold or execution"
        )
        counts["decisions"] += 1
        counts["held"] += int(hold)
        for fresh, panel in ((False, scores), (True, extra)):
            y = controls(cache, s, t, c, req, fresh=fresh)
            regime = "shift" if c in ("shift", "both") else "stable"
            require(
                digest({}, y) == panel["control_hashes"][f"{s}-{t}-{regime}"],
                "Changed control costs",
            )
            for h in HORIZONS:
                b = row["horizons"][h]
                f = b["forecast"]
                names = f["plans"]
                pred = b["calibrated"]
                costs = y[h].sum(-1)
                diff = y[h] - y[h][:, :1]
                harm = np.asarray((diff > 60).any(axis=-1))
                success = (costs < costs[:, :1]) & ~harm
                mean = costs.mean(0)
                singles = [j for j, n in enumerate(names) if len(row["actions"][n]) == 1]
                coverage = np.mean(
                    (costs[:, 0] >= f["total_p10"][0]) & (costs[:, 0] <= f["total_p90"][0])
                )
                probability_error = np.mean(
                    np.abs(harm[:, singles].mean(0) - np.asarray(pred["p_loss60"])[singles])
                )
                bad = coverage < 0.6 or probability_error >= 0.15 - 1e-12
                if not fresh:
                    atoms = arrays[h]
                    weights = np.asarray(b["weights"])
                    np.testing.assert_allclose(
                        np.average(atoms.mean(1), axis=0, weights=weights),
                        f["predicted_by_unit"],
                        rtol=1e-12,
                    )
                    effect = atoms - atoms[:, :, :1]
                    loss = (effect > 60).any(axis=-1)
                    gain = effect.sum(-1) < 0
                    for field, event in (
                        ("p_worse", effect > 0),
                        ("p_loss60", loss),
                        ("p_gain", gain),
                        ("p_success", gain & ~loss),
                    ):
                        np.testing.assert_allclose(
                            np.average(event.mean(1), axis=0, weights=weights), f[field], atol=1e-12
                        )
                    require(
                        bool(bad) == b["metrics"]["reliability"]["unreliable"],
                        "Wrong reliability label",
                    )
                    for joint, single in b["aliases"].items():
                        j, k = names.index(joint), names.index(single)
                        np.testing.assert_array_equal(
                            atoms[weights > 0, :, j], atoms[weights > 0, :, k]
                        )
                        require(
                            all(v[j] == v[k] for v in pred.values()),
                            "Equivalent forecast received different risks",
                        )
                    counts["plan_horizon_comparisons"] += len(names)
                    counts["horizon_decisions"] += 1
                # Verify constrained choice independently, including all ties and unchanged alerts.
                predicted = np.sum(f["predicted_by_unit"], axis=1)
                for arm in ("single", "combined"):
                    allowed = singles if arm == "single" else list(range(1, len(names)))
                    ranked = [
                        j
                        for j in allowed
                        if predicted[j] < predicted[0]
                        and pred["p_success"][j] >= 0.65
                        and pred["p_loss60"][j] <= 0.20
                    ]
                    j = min(
                        ranked,
                        key=lambda i: (predicted[i], len(row["actions"][names[i]]), i),
                        default=0,
                    )
                    require(names[j] == b["screen"][arm], "Invalid review ranking")
                    if arm == "combined":
                        require(b["review"] == ("no_op" if hold else names[j]), "Hold bypassed")
                    require(
                        all(
                            any(v) == flag
                            for v, flag in zip(f["flagged_by_unit"], f["flagged"], strict=True)
                        ),
                        "Changed alert",
                    )
                    if c == "stable":
                        metrics.setdefault((str(fresh), h, arm), []).append(
                            [
                                float(j != 0),
                                float(mean[0] - mean[j]),
                                float(success[:, j].mean()),
                                float(harm[:, j].mean()),
                            ]
                        )
                if c in ("stable", "shift") and t > 4:
                    metrics.setdefault((str(fresh), h, "monitor"), []).append(
                        [float(bad), float(hold)]
                    )
    for fresh, panel in ((False, summary), (True, extra)):
        result = panel["results"]
        for h in HORIZONS:
            for arm in ("single", "combined"):
                a = np.asarray(metrics[str(fresh), h, arm])
                v = result["plans"]["stable"][h][arm]
                np.testing.assert_allclose(a.mean(0)[:2], [v["rate"], v["gain"]], atol=1e-10)
                if a[:, 0].sum():
                    np.testing.assert_allclose(
                        a[a[:, 0] > 0, 2:].mean(0), [v["success"], v["loss60"]]
                    )
                else:
                    require(v["success"] is None and v["loss60"] is None, "Missing denominator")
            r = result["reliability"]["pooled"][h]["withhold"]
            bad, hold = np.asarray(metrics[str(fresh), h, "monitor"], dtype=bool).T
            for k, vv in (("sensitivity", hold[bad]), ("specificity", ~hold[~bad])):
                require(
                    r[k] == (float(vv.mean()) if len(vv) else None), "Mismatched classification"
                )
    return {
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "issued_sha256": scores["issued_sha256"],
        "unique_test_requests": len(unique),
        "paired_prechange_sites": len(first),
        "counts": dict(counts),
        "primary_test_paths": scores["unique_control_paths"],
        "fresh_test_paths": extra["unique_control_paths"],
        "checked": [
            "unchanged_issuance",
            "prechange_identity",
            "monitor_hold",
            "no_execution",
            "forecast_means_and_events",
            "alias_risks",
            "original_alerts",
            "review_ranking",
            "stable_review_metrics",
            "reliability_classification",
            "both_control_series",
        ],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "cache", "results", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    freeze(args.output, audit(Models.open(args.models), args.cache, args.results))
