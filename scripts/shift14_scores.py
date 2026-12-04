"""Paired assessment of sealed regime alerts, probability errors and combined plans.

The monitor is scored against the simulated mechanism and, separately, against
poor predictive performance. Only the scorer sees controls. Plan comparisons
use one common full-menu oracle and count abstention as maintaining the baseline.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS
from scripts.selection_scores import events
from scripts.shift14_data import CHANGE, CONDITIONS, TEST, TICKS
from scripts.summarize_selection import paired

Row = dict[str, Any]
HORIZONS = ("H4", "H8")
ARMS = ("single", "combined", "single_guarded", "combined_guarded")
CONTRASTS = {
    "before": ("combined", "single"),
    "after": ("combined_guarded", "single_guarded"),
    "guard_combined": ("combined_guarded", "combined"),
    "guard_single": ("single_guarded", "single"),
}


def _ratio(x: int, n: int) -> float | None:
    return x / n if n else None


def _mean(rows: list[Row], key: str) -> float | None:
    return float(np.mean([r[key] for r in rows])) if rows else None


def _numbers(x: Any, shape: tuple[int, ...]) -> Array:
    v = np.asarray(x, dtype=float)
    if v.shape != shape or not np.isfinite(v).all() or np.any(v < 0):
        raise ValueError("Invalid waits or probabilities")
    return v


def _evaluate(block: Row, actions: Row, withhold: bool, y: Array) -> None:
    f, c = block["forecast"], block["calibrated"]
    names = f["plans"]
    n = len(names)
    single = [i for i, k in enumerate(names) if actions.get(k) == [k]]
    if (
        not single
        or names[0] != "no_op"
        or len(set(names)) != n
        or set(names) != set(actions)
        or actions["no_op"]
        or any(
            not actions[k]
            or len(set(actions[k])) != len(actions[k])
            or any(actions.get(a) != [a] for a in actions[k])
            or (len(actions[k]) == 1 and actions[k] != [k])
            for k in names[1:]
        )
    ):
        raise ValueError("Invalid action decomposition")
    if (
        len(y) < 2
        or len(f["flagged"]) != n
        or f["flagged"][0]
        or any(type(v) is not bool for v in f["flagged"])
    ):
        raise ValueError("Invalid controls or alerts")
    y = _numbers(y, (len(y), n, 3))
    forecast = _numbers(f["predicted_by_unit"], (n, 3)).sum(1)
    p = _numbers(c["p_loss60"], (n,))
    success = _numbers(c["p_success"], (n,))
    if p[0] or success[0] or (p + success > 1 + 1e-12).any():
        raise ValueError("Inconsistent success and local risk")
    lo, hi = float(f["total_p10"][0]), float(f["total_p90"][0])
    if not 0 <= lo <= hi or not np.isfinite(hi):
        raise ValueError("Invalid baseline interval")
    # Same fields as H4-13, splitting the actual draw count for sensitivity runs.
    totals = y.sum(2)
    mid = len(y) // 2
    actual = y.mean(0)
    ctrl: Row = {
        "by_unit": actual.tolist(),
        "best": int(totals.mean(0).argmin()),
        "unstable_best": bool(totals[:mid].mean(0).argmin() != totals[mid:].mean(0).argmin()),
        **{k: v.mean(0).tolist() for k, v in events(y).items()},
    }
    block["control"] = ctrl

    # Measure forecast quality independently of the action menu and monitor decision.
    effects = actual - actual[:1]
    harm = effects.max(1).clip(min=0)
    cost = actual.sum(1)
    gain = cost[0] - cost
    loss = (y[:, single] - y[:, :1]).max(2) > LOSS_MINUTES
    error = float(np.abs(loss.mean(0) - p[single]).mean())
    coverage = float(((totals[:, 0] >= lo) & (totals[:, 0] <= hi)).mean())
    bad_risk = error >= 0.15 - 1e-12
    bad_interval = coverage < 0.60
    baseline = [0, *single]
    best = min(baseline, key=lambda j: forecast[j])
    is_combo = np.array([len(actions[k]) > 1 for k in names])
    # The comparison single is fixed from forecast means before control outcomes.
    compensates = is_combo & (gain > 0) & (harm < harm[best])
    feasible = (np.asarray(ctrl["p_success"]) >= MIN_SUCCESS) & (
        np.asarray(ctrl["p_loss60"]) <= MAX_LOSS
    )
    metrics: Row = {
        "best_single": names[best],
        "reliability": {
            "unreliable": bad_interval or bad_risk,
            "bad_interval": bad_interval,
            "bad_risk": bad_risk,
            "coverage": coverage,
            "wait_mae": float(np.abs(totals[:, 0] - forecast[0]).mean()),
            "loss_mae": error,
            "brier_loss60": float(((loss - p[single]) ** 2).mean()),
        },
        "opportunity": {
            "any_compensation": bool(compensates.any()),
            "any_passing_combo": bool((is_combo & feasible).any()),
            "any_passing_single": bool(feasible[single].any()),
            "extra_oracle_gain": float(cost[baseline].min() - cost.min()),
        },
    }
    # Check archived decisions against the eligibility and tie rules without
    # consulting control outcomes. Scoring must never silently repair an issue.
    eligible = (p <= MAX_LOSS) & (success >= MIN_SUCCESS) & (forecast < forecast[0])
    for group, allowed in (("single", single), ("combined", range(1, n))):
        winner = min(
            (j for j in allowed if eligible[j]),
            default=0,
            key=lambda j: (forecast[j], len(actions[names[j]]), j),
        )
        if block["screen"][group] != names[winner]:
            raise ValueError("Proposal violates review criteria")
    expected_review = "no_op" if withhold else block["screen"]["combined"]
    if block.get("review", expected_review) != expected_review:
        raise ValueError("Review does not respect the monitor")
    if "flagged_by_unit" in f:
        flags = np.asarray(f["flagged_by_unit"])
        if (
            flags.shape != (n, 3)
            or flags.dtype.kind != "b"
            or flags.any(1).tolist() != f["flagged"]
        ):
            raise ValueError("Inconsistent local alerts")
    for arm in ARMS:
        base = arm.removesuffix("_guarded")
        i = names.index(block["screen"][base])
        if arm != base and withhold:
            i = 0
        metrics[arm] = {
            "choice": names[i],
            "rate": float(i != 0),
            "gain": float(gain[i]),
            "regret": float(cost[i] - cost.min()),
            "worst_unit": float(harm[i]),
            "combo": bool(is_combo[i]),
            "compensated": bool(compensates[i]),
            "gain_vs_best_single": float(gain[i] - gain[best]),
            "harm_vs_best_single": float(harm[i] - harm[best]),
            "success": ctrl["p_success"][i],
            "loss60": ctrl["p_loss60"][i],
            "predicted_success": float(success[i]),
            "predicted_loss60": float(p[i]),
            "flagged": f["flagged"][i],
        }
    block["metrics"] = metrics


def evaluate_row(row: Row, outcomes: dict[str, Array]) -> Row:
    """Copy sealed decisions. Add evaluator-only evidence for both horizons."""
    result = deepcopy(row)
    if result.get("selected_plan", "no_op") != "no_op":
        raise ValueError("Comparison may never execute a plan")
    monitor = result["monitor"]
    if any(type(monitor[k]) is not bool for k in ("drift", "stale", "withhold")) or (
        (monitor["drift"] or monitor["stale"]) and not monitor["withhold"]
    ):
        raise ValueError("Monitor flags inconsistent")
    if set(result["horizons"]) != set(HORIZONS) or set(outcomes) != set(HORIZONS):
        raise ValueError("Both horizons required")
    for h in HORIZONS:
        _evaluate(result["horizons"][h], result["actions"], monitor["withhold"], outcomes[h])
    return result


def _quality(group: list[Row]) -> Row:
    return {
        "n": len(group),
        "unreliable_rate": _mean(group, "unreliable"),
        **{
            k: _mean(group, k)
            for k in (
                "bad_interval",
                "bad_risk",
                "coverage",
                "wait_mae",
                "loss_mae",
                "brier_loss60",
            )
        },
    }


def _confusion(tp: int, fp: int, fn: int, tn: int) -> Row:
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "sensitivity": _ratio(tp, tp + fn),
        "specificity": _ratio(tn, tn + fp),
        "precision": _ratio(tp, tp + fp),
    }


def _classification(rows: list[Row], h: str, flag: str) -> Row:
    kept: list[Row] = []
    withheld: list[Row] = []
    for r in rows:
        group = withheld if r["monitor"][flag] else kept
        group.append(r["horizons"][h]["metrics"]["reliability"])

    def compare(key: str) -> Row:
        tp = sum(bool(m[key]) for m in withheld)
        fn = sum(bool(m[key]) for m in kept)
        return _confusion(tp, len(withheld) - tp, fn, len(kept) - fn)

    return {
        "n": len(rows),
        "rate": len(withheld) / len(rows),
        "unreliable_rate": _mean(kept + withheld, "unreliable"),
        **compare("unreliable"),
        "interval_only": compare("bad_interval"),
        "risk_only": compare("bad_risk"),
        "kept": _quality(kept),
        "withheld": _quality(withheld),
    }


def _detection(rows: list[Row]) -> Row:
    sites = {r["site"] for r in rows}
    first = {
        s: min(
            (
                r["tick"]
                for r in rows
                if r["site"] == s and r["tick"] > CHANGE and r["monitor"]["drift"]
            ),
            default=None,
        )
        for s in sites
    }
    times = [(t - CHANGE) * 30 for t in first.values() if t is not None]
    by_tick = {}
    for tick in TICKS:
        monitors = [r["monitor"] for r in rows if r["tick"] == tick]
        by_tick[str(tick)] = {k: _mean(monitors, k) for k in ("drift", "stale", "withhold")}
    return {
        "sites": len(sites),
        "drift_sites": len(times),
        "drift_by_15": len(times) / len(sites),
        "median_minutes_if_detected": float(np.median(times)) if times else None,
        "stale_at_9": by_tick["9"]["stale"],
        "by_tick": by_tick,
    }


def _plan_summary(records: list[Row]) -> Row:
    kept = [v for v in records if v["choice"] != "no_op"]
    combos = [v for v in kept if v["combo"]]
    return {
        "n": len(records),
        "kept": len(kept),
        "rate": len(kept) / len(records),
        **{
            k: _mean(kept, k)
            for k in ("success", "loss60", "predicted_success", "predicted_loss60")
        },
        "flagged_rate": _mean(kept, "flagged"),
        "combos": len(combos),
        "compensated": sum(v["compensated"] for v in combos),
        "combo_gain_vs_best_single": _mean(combos, "gain_vs_best_single"),
        "combo_harm_vs_best_single": _mean(combos, "harm_vs_best_single"),
        **{k: _mean(records, k) for k in ("gain", "regret", "worst_unit")},
        "unconditional_loss60": _mean(records, "loss60"),
        "unconditional_success": _mean(records, "success"),
    }


def _plans(rows: list[Row], h: str) -> Row:
    by_site: dict[int, list[Row]] = {}
    for r in rows:
        by_site.setdefault(r["site"], []).append(r["horizons"][h]["metrics"])
    items = [v for s in sorted(by_site) for v in by_site[s]]
    comparisons = {}
    for label, (a, b) in CONTRASTS.items():
        comparisons[label] = {
            k: paired(
                [float(np.mean([v[a][k] - v[b][k] for v in by_site[s]])) for s in sorted(by_site)]
            )
            for k in ("gain", "rate", "regret", "worst_unit", "loss60", "success")
        }
    opportunities = [v["opportunity"] for v in items]
    return {
        **{arm: _plan_summary([v[arm] for v in items]) for arm in ARMS},
        "contrasts": comparisons,
        "opportunity": {k: _mean(opportunities, k) for k in opportunities[0]},
    }


def _conditional_intervals(rows: list[Row], h: str) -> Row:
    """Primary ratios. Resample complete sites, recording undefined bootstrap samples."""
    by_site = np.zeros((len(TEST), 6))
    for r in rows:
        i = TEST.index(r["site"])
        m = r["horizons"][h]["metrics"]
        if r["condition"] == "stable" and m["combined"]["rate"]:
            by_site[i, :3] += [1, m["combined"]["success"], m["combined"]["loss60"]]
        if r["condition"] in ("stable", "shift") and r["tick"] > CHANGE:
            bad = m["reliability"]["unreliable"]
            hold = r["monitor"]["withhold"]
            by_site[i, 3:] += [bad, bad and hold, not bad and not hold]
    indices = np.random.default_rng(513).integers(len(TEST), size=(10000, len(TEST)))
    resampled = by_site[indices].sum(axis=1)

    def interval(num: Array, den: Array) -> Row:
        ok = den > 0
        return {
            "valid": int(ok.sum()),
            "site_bootstrap95": np.percentile(num[ok] / den[ok], [2.5, 97.5]).tolist()
            if ok.any()
            else None,
        }

    retained, success, loss, bad_count, tp, tn = resampled.T
    total = 2 * (len(TICKS) - 1) * len(TEST)
    return {
        "success": interval(success, retained),
        "loss60": interval(loss, retained),
        "sensitivity": interval(tp, bad_count),
        "specificity": interval(tn, total - bad_count),
    }


def _at_least(value: float | None, target: float) -> bool:
    return value is not None and value >= target


def summarize(rows: list[Row]) -> Row:
    """Summarize a complete paired panel. Never treat four conditions as independent sites."""
    expected = {(s, c, t) for s in TEST for c in CONDITIONS for t in TICKS}
    if (
        len(rows) != len(expected)
        or {(r["site"], r["condition"], r["tick"]) for r in rows} != expected
    ):
        raise ValueError("Require every evaluation site, condition and decision exactly once")
    groups = {c: [r for r in rows if r["condition"] == c] for c in CONDITIONS}
    detection = {c: _detection(v) for c, v in groups.items()}
    plans = {c: {h: _plans(v, h) for h in HORIZONS} for c, v in groups.items()}
    reliability = {}
    for c, v in {**groups, "pooled": groups["stable"] + groups["shift"]}.items():
        post = [r for r in v if r["tick"] > CHANGE]
        reliability[c] = {
            h: {flag: _classification(post, h, flag) for flag in ("withhold", "stale")}
            for h in HORIZONS
        }
    checks: Row = {
        "drift_detection": detection["shift"]["drift_by_15"] >= 0.60,
        "stable_false_drift": detection["stable"]["drift_by_15"] <= 0.10,
        "delay_detection": detection["delay"]["stale_at_9"] >= 0.80,
    }
    for h in HORIZONS:
        classifier = reliability["pooled"][h]["withhold"]
        g = plans["stable"][h]
        contrast = g["contrasts"]["before"]
        combined = g["combined"]
        checks[h] = {
            "sensitivity": _at_least(classifier["sensitivity"], 0.50),
            "specificity": _at_least(classifier["specificity"], 0.75),
            "review_increase": _at_least(contrast["rate"]["difference"], 0.05),
            "gain_improvement": contrast["gain"]["difference"] > 0
            and contrast["gain"]["site_bootstrap95"][0] > 0,
            "success": _at_least(combined["success"], MIN_SUCCESS),
            "loss60": combined["loss60"] is not None and combined["loss60"] <= MAX_LOSS,
        }
    return {
        "bootstrap": {"unit": "site", "draws": 10000, "seed": 513},
        "primary_intervals": {h: _conditional_intervals(rows, h) for h in HORIZONS},
        "checks": checks,
        "detection": detection,
        "reliability": reliability,
        "plans": plans,
    }
