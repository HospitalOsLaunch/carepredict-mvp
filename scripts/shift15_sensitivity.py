"""Post-protocol checks on the same sites, without changing any primary decision.

The two additional controls use 32 forecasts initially and a fixed half at
every later review. Their 16 candidates per regime match the adaptive sample
size without conditioning on observations. Both halves are reported.
The immediate-plan diagnostic selects and scores on the same realized draws.
It is intentionally optimistic and never feeds the planner.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenarios import Array, initial_state
from scripts.shift15_experiment import digest, load, run, save
from scripts.shift15_menu import root, start
from scripts.shift15_metrics import HORIZONS, POLICIES, REGIMES, Row, summary
from scripts.shift15_policy import Planner
from scripts.shift15_world import SITES, SMOKE, request, truth

HALVES = ("blind_first", "blind_last")


def _integrate(world: Array, initial: Array, end: int) -> Array:
    """Independently sum each trapezoid over consecutive half hours."""
    right = world[:, :, :end, :, 0]
    left = np.empty_like(right)
    left[:, :, 0] = initial
    left[:, :, 1:] = right[:, :, :-1]
    minutes = ((left + right) * 15.0).sum(axis=2)
    return np.asarray(minutes - minutes[:, :1])


def _audit_row(row: Row, planner: Planner, world: Array, delta: Array, end: int) -> None:
    first, last, switch = row["initial"], row["final"], row["changed_at"]
    if not (
        0 <= first < len(planner.plans)
        and 0 <= last < len(planner.plans)
        and planner.starts[first] <= 0
        and row["initial_label"] == planner.labels[first]
        and row["final_label"] == planner.labels[last]
        and len(row["trace"]) == end
    ):
        raise ValueError("Invalid plan or incomplete review trace")
    if switch is None:
        if first != last:
            raise ValueError("Unrecorded revision")
    elif (
        row["policy"] in ("nominal", "robust")
        or not 0 < switch < end
        or planner.starts[last] != switch
        or root(planner.plans, planner.plans[last]) != first
        or not np.array_equal(world[first, :switch], world[last, :switch])
    ):
        raise ValueError("Invalid revision, prefix or commitment")
    flags: set[str] = set()
    for t, step in enumerate(row["trace"]):
        chosen = last if switch is not None and t >= switch else first
        flags.update(step["alerts"])
        if (
            step["tick"] != t
            or step["index"] != chosen
            or step["choice"] != planner.labels[chosen]
            or step["cumulative_alerts"] != sorted(flags)
        ):
            raise ValueError("Inconsistent branch or dropped alert")
    if not np.array_equal(row["delta"], delta[last]):
        raise ValueError("Incorrect paired wait")


def _eligible(delta: Array, immediate: list[int]) -> list[int]:
    # Axes: draw, regime, plan, unit. At origin both references are maintenance.
    if not np.isfinite(delta).all():
        raise ValueError("Invalid realized controls")
    gains = -delta.sum(axis=-1)
    severe = delta.max(axis=-1) > 60
    ok = (
        (gains.mean(axis=0) > 0)
        & (((gains > 0) & ~severe).mean(axis=0) >= 0.65)
        & (severe.mean(axis=0) <= 0.20)
    ).all(axis=0)
    return [p for p in immediate if p != 0 and ok[p]]


def _counts(sites: list[Row]) -> Row:
    return {
        "eligible_sites": sum(bool(r["eligible"]) for r in sites),
        "eligible_plans": sum(len(r["eligible"]) for r in sites),
        "robust_sites": sum(r["robust"] != 0 for r in sites),
        "overlap_sites": sum(bool(r["eligible"]) and r["robust"] != 0 for r in sites),
        "matched_plans": sum(r["robust"] in r["eligible"] for r in sites),
        "sites": sites,
    }


def _half(rows: list[Row], replacements: list[Row]) -> Row:
    panel = [r for r in rows if r["policy"] != "blind"] + replacements
    return {
        h: {
            "regimes": {g: cell["blind"] for g, cell in data["regimes"].items()},
            "adaptive_vs_half": data["contrasts"]["adaptive_vs_blind"],
        }
        for h, data in summary(panel)["horizons"].items()
    }


def audit(bank: Path, source: Path) -> Row:
    manifest = json.loads((source / "manifest.json").read_text())
    smoke = manifest["scope"] == "smoke"
    sites = [SMOKE] if smoke else list(SITES)
    draws = 2 if smoke else 32
    protocol = Path(__file__).resolve().parents[1] / "docs/decision_support/SHIFT15_PROTOCOL.md"
    if (
        manifest["scope"] not in ("smoke", "synthetic_development")
        or manifest["G2"] != "NO_GO"
        or manifest["protocol"] != digest(protocol)
        or manifest["files"] != {k: digest(source / k) for k in ("rows.json", "summary.json")}
        or manifest["forecast_banks"] != {str(s): digest(bank / f"{s}.npz") for s in sites}
    ):
        raise ValueError("Primary manifest mismatch")
    rows: list[Row] = json.loads((source / "rows.json").read_text())
    if (
        {r["site"] for r in rows} != set(sites)
        or {r["draw"] for r in rows} != set(range(draws))
        or summary(rows) != json.loads((source / "summary.json").read_text())
    ):
        raise ValueError("Primary panel or summary mismatch")
    indexed = {(r["site"], r["draw"], r["horizon"], r["regime"], r["policy"]): r for r in rows}
    comparisons: dict[str, list[Row]] = {k: [] for k in HALVES}
    hindsight: dict[str, list[Row]] = {h: [] for h in HORIZONS}
    prefixes = 0
    for site in sites:
        req = request(site)
        planner = load(bank, site)
        initial = initial_state(req)[:, 0]
        immediate = []
        branches = []
        for j, plan in enumerate(planner.plans):
            req.check_plan(plan.moves)
            tick = start(req, plan)
            if tick <= 0:
                immediate.append(j)
            else:
                branches.append((j, root(planner.plans, plan), tick))
        realized: dict[str, list[Array]] = {h: [] for h in HORIZONS}
        decisions: dict[tuple[str, str], int] = {}
        fixed: dict[tuple[str, str], tuple[int, int | None]] = {}
        for draw in range(draws):
            paths = truth(req, site, planner.plans, draw)
            for j, base, tick in branches:
                if not np.array_equal(paths[:, j, :tick], paths[:, base, :tick]):
                    raise ValueError("Delayed branch changes the realized past")
                prefixes += len(REGIMES)
            for h in HORIZONS:
                end = int(h[1:]) * 2
                changes = _integrate(paths, initial, end)
                realized[h].append(changes)
                for k, g in enumerate(REGIMES):
                    world = paths[k]
                    for p in (*POLICIES, *HALVES):
                        if p in HALVES:
                            row = run(planner, world, end, p)
                            comparisons[p].append(
                                {
                                    "site": site,
                                    "draw": draw,
                                    "regime": g,
                                    "horizon": h,
                                    "policy": "blind",
                                    **{
                                        key: row[key]
                                        for key in ("initial", "final", "changed_at", "delta")
                                    },
                                }
                            )
                        else:
                            row = indexed[site, draw, h, g, p]
                        _audit_row(row, planner, world, changes[k], end)
                        origin = (h, "nominal" if p == "nominal" else "robust")
                        if decisions.setdefault(origin, row["initial"]) != row["initial"]:
                            raise ValueError("Different initial decision")
                        if p != "adaptive":
                            outcome = (row["final"], row["changed_at"])
                            if fixed.setdefault((h, p), outcome) != outcome:
                                raise ValueError("Blind or fixed decision varies with outcomes")
        for h in HORIZONS:
            hindsight[h].append(
                {
                    "site": site,
                    "eligible": _eligible(np.stack(realized[h]), immediate),
                    "robust": decisions[h, "robust"],
                }
            )
        print("Verified", site, flush=True)
    return {
        "G2": "NO_GO",
        "scope": manifest["scope"],
        "manifest_sha256": digest(source / "manifest.json"),
        "audit": {
            "sites": len(sites),
            "draws_per_site": draws,
            "rows": len(rows),
            "changes": sum(r["changed_at"] is not None for r in rows),
            "prefixes": prefixes,
            "summary_match": True,
        },
        "halves": {k: _half(rows, v) for k, v in comparisons.items()},
        "hindsight": {h: _counts(cells) for h, cells in hindsight.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    save(args.output, audit(args.bank, args.input))


if __name__ == "__main__":
    main()
