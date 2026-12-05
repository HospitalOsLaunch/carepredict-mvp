"""Paired site-level comparisons and prediction checks on matched support."""

from __future__ import annotations

from itertools import product

import numpy as np

from scripts.shift16_cal import fit
from scripts.shift16_policy import POLICIES, REGIMES, Row
from scripts.shift16_world import CAL


def panel(rows: list[Row], sites: list[int], draws: int, arms: tuple[str, ...]) -> None:
    keys = {(r["site"], r["draw"], r["regime"], r["end"], r["policy"]) for r in rows}
    if len(keys) != len(rows) or keys != set(product(sites, range(draws), REGIMES, (8, 16), arms)):
        raise ValueError("Incomplete or duplicated panel")
    for r in rows:
        if len(r["trace"]) != r["end"]:
            raise ValueError("Incomplete history")
        count = 0
        for t, step in enumerate(r["trace"]):
            if (step["tick"], step["prior"]) != (t, count):
                raise ValueError("Broken history")
            count += int(step["reason"] == "selected")
        d = np.asarray(r["delta"])
        if (
            count != r["actions"]
            or d.shape != (3,)
            or not np.isfinite(d).all()
            or (not count and d.any())
            or r["harmed"] != bool(d.max() > 60)
            or r["won"] != bool(d.sum() < 0 and d.max() <= 60)
        ):
            raise ValueError("Invalid realized outcome")


def refit(rows: list[Row]) -> Row:
    panel(rows, list(CAL), 4, ("calibrated",))
    result: Row = {}
    for end in (8, 16):
        group: Row = {}
        for t in range(end):
            gate = []
            terminal = []
            for r in rows:
                if r["end"] != end:
                    continue
                meta = {k: r[k] for k in ("site", "draw", "regime")}
                step = r["trace"][t]
                if step["candidate"] is not None:
                    gate.append({**meta, **step})
                terminal.append({**meta, **step["outlook"]})
            group[str(t)] = {"gate": fit(gate, end, t), "outlook": fit(terminal, end, t)}
        result[str(end)] = group
    return result


def risk(rows: list[Row]) -> Row:
    supported = [r for r in rows if r["corrected_success"] is not None]
    scores: Row = {"n": len(rows), "supported": len(supported)}
    for metric, target in (("success", "won"), ("loss", "harmed")):
        for kind, prefix in (("raw", ""), ("corrected", "corrected_")):
            p = np.asarray([r[prefix + metric] for r in supported], dtype=float)
            y = np.asarray([r[target] for r in supported], dtype=float)
            if (
                not np.isfinite(p).all()
                or ((p < 0) | (p > 1)).any()
                or not np.isin(y, [0, 1]).all()
            ):
                raise ValueError("Invalid risk pair")
            scores[f"{kind}_{metric}_brier"] = float(np.mean((p - y) ** 2)) if len(p) else None
            scores[f"{kind}_{metric}_mean"] = float(p.mean()) if len(p) else None
            scores[f"observed_{metric}"] = float(y.mean()) if len(y) else None
    return scores


def cell(rows: list[Row]) -> Row:
    active = [r for r in rows if r["actions"]]
    delta = np.array([r["delta"] for r in rows])
    return {
        "n": len(rows),
        "active": len(active),
        "revised": sum(any(t["reason"] == "selected" for t in r["trace"][1:]) for r in rows),
        "multiple": sum(r["actions"] > 1 for r in rows),
        "gain": float(-delta.sum(-1).mean()),
        "mean_delta": delta.mean(0).tolist(),
        "success": sum(r["won"] for r in active) / len(active) if active else None,
        "loss": sum(r["harmed"] for r in active) / len(active) if active else None,
    }


def summary(rows: list[Row]) -> Row:
    sites = sorted({r["site"] for r in rows})
    draws = len({r["draw"] for r in rows})
    if not sites:
        raise ValueError("Empty panel")
    panel(rows, sites, draws, POLICIES)
    n = len(sites)
    weights = np.random.default_rng(1616).multinomial(n, np.full(n, 1 / n), size=10000)
    horizons: Row = {}
    for end in (8, 16):
        subset = [r for r in rows if r["end"] == end]
        regimes: Row = {}
        values = np.zeros((n, 3, 4))
        for g, name in enumerate(REGIMES):
            regimes[name] = {}
            for i, arm in enumerate(POLICIES):
                group = [r for r in subset if r["policy"] == arm and r["regime"] == name]
                regimes[name][arm] = cell(group)
                for r in group:
                    values[sites.index(r["site"]), g, i] -= sum(r["delta"]) / draws
        # Average by site before taking the least favorable regime for each policy.
        means = np.concatenate(
            (values.mean(0, keepdims=True), (weights @ values.reshape(n, -1) / n).reshape(-1, 3, 4))
        )
        means = np.concatenate((means, means.min(1, keepdims=True)), axis=1)
        contrasts = {}
        for a, b in ((1, 0), (2, 1), (3, 2), (3, 0)):
            diff = means[:, :, a] - means[:, :, b]
            lo, hi = np.quantile(diff[1:], [0.025, 0.975], axis=0)
            contrasts[f"{POLICIES[a]}_vs_{POLICIES[b]}"] = {
                name: {"estimate": float(diff[0, k]), "low": float(lo[k]), "high": float(hi[k])}
                for k, name in enumerate((*REGIMES, "worst"))
            }
        steps = [s for r in subset if r["policy"] == "calibrated" for s in r["trace"]]
        proposals = [s for s in steps if s["candidate"] is not None]
        scores = risk(proposals)
        cells = [v["calibrated"] for v in regimes.values()]
        checks = {
            "gain": contrasts["calibrated_vs_nearest"]["worst"]["low"] > 0,
            "coverage": all(c["active"] / c["n"] >= 0.05 for c in cells),
            "success": all(c["success"] is not None and c["success"] >= 0.65 for c in cells),
            "loss": all(c["loss"] is not None and c["loss"] <= 0.20 for c in cells),
            "support": bool(scores["n"] and scores["supported"] / scores["n"] >= 0.8),
            "brier": bool(
                scores["supported"]
                and all(
                    scores[f"corrected_{k}_brier"] < scores[f"raw_{k}_brier"]
                    for k in ("success", "loss")
                )
            ),
        }
        horizons[f"H{end // 2}"] = {
            "regimes": regimes,
            "contrasts": contrasts,
            "risk": scores,
            "outlook": risk([s["outlook"] for s in steps]),
            "outlook_unlocked": risk([s["outlook"] for s in steps if not s["locked"]]),
            "checks": checks,
            "passed": all(checks.values()),
            "risk_by_phase": {
                name: risk([s for s in proposals if bool(s["prior"]) == later])
                for name, later in [("first", False), ("later", True)]
            },
            "selected_risk": risk([s for s in proposals if s["reason"] == "selected"]),
        }
    return {"sites": n, "draws": draws, "horizons": horizons}
