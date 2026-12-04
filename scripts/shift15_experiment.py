"""Closed-loop synthetic replay. Reveal only the realized branch up to each review."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.shift15_bank import MODEL_SHA256, key
from scripts.shift15_menu import menu
from scripts.shift15_metrics import POLICIES, summary
from scripts.shift15_paths import check_prefix
from scripts.shift15_policy import REGIMES, STOCKS, Planner, Row, costs
from scripts.shift15_world import SITES, SMOKE, request, truth


def save(path: Path, data: Any) -> None:
    with path.open("x") as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        f.write("\n")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(bank: Path, site: int) -> Planner:
    req = request(site)
    with np.load(bank / f"{site}.npz", allow_pickle=False) as data:
        if str(data["model"]) != MODEL_SHA256:
            raise ValueError("Wrong model in forecast bank")
        if str(data["key"]) != key(req, menu(req)):
            raise ValueError("Wrong request or action menu")
        return Planner(req, data["paths"])


def run(planner: Planner, world: Array, end: int, policy: str) -> Row:
    current = 0
    alerts: set[str] = set()
    trace = []
    changed = None
    for t in range(end):
        prefix = np.take(world[current, :t], STOCKS, axis=-1)
        decision = planner.review(policy, end, t, current, prefix)
        following = decision["index"]
        if t and following != current:
            if changed is not None or not np.array_equal(world[following, :t], world[current, :t]):
                raise ValueError("Changed a commitment or the past")
            changed = t
        alerts.update(decision["alerts"])
        decision["cumulative_alerts"] = sorted(alerts)
        trace.append(decision)
        current = following
    initial = trace[0]["index"]
    paired = costs(world[[0, current]], end)
    return {
        "policy": policy,
        "horizon": f"H{end // 2}",
        "initial": initial,
        "final": current,
        "initial_label": planner.labels[initial],
        "final_label": planner.labels[current],
        "changed_at": changed,
        "delta": (paired[1] - paired[0]).tolist(),
        "trace": trace,
    }


def evaluate(bank: Path, site: int, draws: int) -> list[Row]:
    planner = load(bank, site)
    rows = []
    req = request(site)
    initial: dict[tuple[int, str], Row] = {}
    for draw in range(draws):
        paths = truth(req, site, planner.plans, draw)
        check_prefix(planner.plans, paths)
        if not np.array_equal(
            paths[:, :, 0], np.broadcast_to(paths[0, :, 0], paths[:, :, 0].shape)
        ):
            raise ValueError("Different starting shocks")
        for regime, world in zip(REGIMES, paths, strict=True):
            for end in (8, 16):
                for policy in POLICIES:
                    row = run(planner, world, end, policy)
                    first = row["trace"][0]
                    k = (end, "nominal" if policy == "nominal" else "robust")
                    if initial.setdefault(k, first) != first:
                        raise ValueError("Origin decision depends on unavailable data")
                    rows.append(dict(site=site, draw=draw, regime=regime, **row))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    dest = args.output
    dest.mkdir(parents=True, exist_ok=False)
    sites = [SMOKE] if args.smoke else list(SITES)
    draws = 2 if args.smoke else 32
    rows = []
    for site in sites:
        rows.extend(evaluate(args.bank, site, draws))
        print("Completed", site, flush=True)
    result = summary(rows)
    if result["sites"] != len(sites) or result["draws_per_site"] != draws:
        raise ValueError("Incomplete panel")
    save(dest / "rows.json", rows)
    save(dest / "summary.json", result)
    protocol = Path(__file__).resolve().parents[1] / "docs/decision_support/SHIFT15_PROTOCOL.md"
    save(
        dest / "manifest.json",
        {
            "G2": "NO_GO",
            "scope": "smoke" if args.smoke else "synthetic_development",
            "protocol": digest(protocol),
            "model_sha256": MODEL_SHA256,
            "files": {k: digest(dest / k) for k in ("rows.json", "summary.json")},
            "forecast_banks": {s: digest(args.bank / f"{s}.npz") for s in sites},
        },
    )


if __name__ == "__main__":
    main()
