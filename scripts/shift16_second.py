"""Separate controlled exposure study. Never supplies maps to the primary policy."""

from __future__ import annotations

import argparse
import gc
from pathlib import Path

import numpy as np

from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.shift15_experiment import digest, save
from scripts.shift16_cal import fit
from scripts.shift16_experiment import Episode, World, bundle
from scripts.shift16_menu import label
from scripts.shift16_metrics import risk
from scripts.shift16_policy import BASE, REGIMES, Policy, Row
from scripts.shift16_world import CAL, TEST, request

DRAWS = (2000, 2001)
PROTOCOL = Path(__file__).resolve().parents[1] / "docs/decision_support/SHIFT16_SECOND.md"


def initial(policy: Policy, draw: int) -> Plan:
    if draw not in DRAWS:
        raise ValueError("Unknown controlled exposure")
    return next(
        p
        for p in policy.menu.options(BASE, 0, True)
        if p.priority is None
        and bool(p.cleaning) == (draw == 2001)
        and len(p.moves) == 1
        and p.moves[0].fte == 0.5
        and p.moves[0].end_min == 60
    )


def start(w: World, g: int, end: int, arm: str) -> Episode:
    e = Episode(w, g, end, arm)
    e.current = initial(w.policy, w.draw)
    e.prior = 1
    e.before.append(BASE)
    e.trace.append({"tick": 0, "reason": "imposed", "choice": label(e.current)})
    return e


def record(e: Episode) -> Row:
    first = e.before[1]
    return {
        **e.meta,
        "first": label(first),
        "final": label(e.current),
        "added": e.current != first,
        "trace": e.trace,
        **e.effect(e.current, first),
    }


def train(models: Models) -> tuple[Row, list[Row]]:
    worlds: list[World] = []
    for site in CAL:
        p = Policy(request(site), models)
        worlds.extend(World(site, d, p) for d in DRAWS)
    maps: Row = {}
    rows: list[Row] = []
    for end in (8, 16):
        episodes = [start(w, g, end, "calibrated") for w in worlds for g in range(3)]
        group: Row = {}
        for t in range(1, end):
            proposals = [e.propose() for e in episodes]
            data = [
                {**e.meta, **s, **y}
                for e, (p, s, y) in zip(episodes, proposals, strict=True)
                if p is not None
            ]
            model = fit(data, end, t)
            group[str(t)] = model
            for e, proposal in zip(episodes, proposals, strict=True):
                e.advance(proposal, model)
        maps[str(end)] = group
        rows.extend(record(e) for e in episodes)
    return maps, rows


def evaluate(site: int, models: Models, maps: Row) -> list[Row]:
    p = Policy(request(site), models)
    rows = []
    for draw in DRAWS:
        w = World(site, draw, p)
        for g in range(3):
            for end in (8, 16):
                for arm in ("wide", "calibrated"):
                    e = start(w, g, end, arm)
                    for t in range(1, end):
                        e.advance(
                            e.propose(), maps[str(end)][str(t)] if arm == "calibrated" else None
                        )
                    rows.append(record(e))
    return rows


def describe(rows: list[Row]) -> Row:
    n = len(TEST)
    weights = np.random.default_rng(1617).multinomial(n, np.full(n, 1 / n), size=10000)
    result: Row = {}
    for end in (8, 16):
        data = [r for r in rows if r["end"] == end]
        steps = [
            s for r in data if r["policy"] == "calibrated" for s in r["trace"][1:] if s["candidate"]
        ]
        groups: Row = {}
        gains = np.zeros((n, 3, 2))
        for g, name in enumerate(REGIMES):
            groups[name] = {}
            for i, arm in enumerate(("wide", "calibrated")):
                group = [r for r in data if r["regime"] == name and r["policy"] == arm]
                if {(r["site"], r["draw"]) for r in group} != {
                    (s, d) for s in TEST for d in DRAWS
                } or len(group) != 2 * n:
                    raise ValueError("Incomplete controlled panel")
                active = [r for r in group if r["added"]]
                for r in group:
                    gains[TEST.index(r["site"]), g, i] -= sum(r["delta"]) / len(DRAWS)
                groups[name][arm] = {
                    "n": len(group),
                    "added": len(active),
                    "gain": float(gains[:, g, i].mean()),
                    "wins": sum(r["won"] for r in active),
                    "losses": sum(r["harmed"] for r in active),
                }
        estimates = np.concatenate(
            (gains.mean(0, keepdims=True), (weights @ gains.reshape(n, -1) / n).reshape(-1, 3, 2))
        )
        estimates = np.concatenate((estimates, estimates.min(1, keepdims=True)), axis=1)
        diff = estimates[:, :, 1] - estimates[:, :, 0]
        result[f"H{end // 2}"] = {
            "risk": risk(steps),
            "regimes": groups,
            "corrected_minus_raw": {
                k: [float(diff[0, j]), *np.quantile(diff[1:, j], [0.025, 0.975]).tolist()]
                for j, k in enumerate((*REGIMES, "worst"))
            },
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dest = args.output
    dest.mkdir(parents=True, exist_ok=False)
    models = bundle(args.models)
    maps, training = train(models)
    save(dest / "training.json", training)
    save(dest / "maps.json", {"protocol": digest(PROTOCOL), "maps": maps})
    print("Controlled maps frozen", flush=True)
    rows = []
    for site in TEST:
        gc.collect()
        rows.extend(evaluate(site, models, maps))
        print("Controlled", site, flush=True)
    save(dest / "rows.json", rows)
    save(
        dest / "summary.json",
        {"G2": "NO_GO", "scope": "synthetic_imposed_first_action", "horizons": describe(rows)},
    )


if __name__ == "__main__":
    main()
