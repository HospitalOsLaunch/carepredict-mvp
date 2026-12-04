"""Site-paired summaries, factorial contrasts and right-censored response times."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np

from scripts.evaluate_intrashift import ARMS, CLOCKS, HORIZONS, PRIMARY, sha
from scripts.intrashift_data import PANELS, SITES, SWITCH, TICKS, WARM
from scripts.latent_pretraining import dump

Row = dict[str, Any]
Sites = dict[int, Row]
GROUPS = {"switch": PANELS[:2], "stable_off": ("always_off",), "stable_on": ("always_on",)}
CONTRASTS = {
    "timing_at_point": {"interval_point": 1, "batch_point": -1},
    "timing_at_mix": {"interval_mix": 1, "batch_mix": -1},
    "mix_at_batch": {"batch_mix": 1, "batch_point": -1},
    "mix_at_interval": {"interval_mix": 1, "interval_point": -1},
    "interaction": {"interval_mix": 1, "interval_point": -1, "batch_mix": -1, "batch_point": 1},
    "both": {"interval_mix": 1, "batch_point": -1},
    "combined_vs_shift": {"interval_mix": 1, "shift_point": -1},
    "combined_vs_frozen": {"interval_mix": 1, "frozen": -1},
    "combined_vs_linear": {"interval_mix": 1, "linear_mix": -1},
    "combined_vs_physical": {"interval_mix": 1, "physical": -1},
}
MEASURES = (
    "regret",
    "worst_unit_change",
    "effect_mae",
    "brier_worse",
    "coverage80",
    "interval_score80",
    "restricted_regret",
)


def read_sites(folder: Path) -> Sites:
    spec = json.loads((folder / "protocol.json").read_bytes())
    if any(
        spec[k] != list(v)
        for k, v in (("sites", SITES), ("panels", PANELS), ("ticks", TICKS), ("arms", ARMS))
    ):
        raise ValueError("Incomplete study design")
    sites = {}
    for site in SITES:
        record = json.loads((folder / f"{site}.json").read_bytes())
        panels = record["panels"]
        if (
            record["site"] != site
            or set(panels) != set(PANELS)
            or record["key"] != sha(dump([spec, record["inputs"]]))
            or record["sha256"] != sha(dump(panels))
        ):
            raise ValueError("Mismatched or damaged site results")
        for panel in panels.values():
            if [p["tick"] for p in panel["probes"]] != list(TICKS) or any(
                [r["tick"] for r in panel["streams"][c]] != list(range(17)) for c in CLOCKS
            ):
                raise ValueError("Missing or unordered decisions")
        sites[site] = panels
    return sites


def forecast(probe: Row, clock: str, horizon: str, arm: str) -> Row:
    row: Row = probe["predictions"][probe["references"][clock][arm]][horizon]
    return row


def first_pair(rows: list[Row], name: str, target: bool) -> int | None:
    """Absolute tick of the second consecutive match. Never join across gaps."""
    return next(
        (
            b["tick"]
            for a, b in zip(rows, rows[1:], strict=False)
            if b["tick"] == a["tick"] + 1
            and all(bool(r["states"][name]["scale"]) == target for r in (a, b))
        ),
        None,
    )


def detection(sites: Sites, clock: str, name: str, panel: str) -> Row:
    target = panel == "off_on"
    hits = []
    for site, panels in sites.items():
        all_rows = panels[panel]["streams"][clock]
        rows = all_rows[SWITCH + 1 :]
        # Require evidence actually consumed by the filter. Shift and held-back
        # controls cannot use any post-change evidence before shift completion.
        ready = [
            r
            for r in rows
            if r["post_change_used"]
            and (name in ("interval", "linear") or r["states"]["shift"]["shifts"] > WARM)
        ]
        first = ready[0]["tick"] if ready else None
        hit = first_pair(rows, name, target)
        after = first_pair(ready, name, target)
        hits.append(
            {
                "site": site,
                "correct_before": bool(all_rows[SWITCH]["states"][name]["scale"]) != target,
                "confirmed_minutes": None if hit is None else (hit - SWITCH) * 30,
                "first_used_minutes": None if first is None else (first - SWITCH) * 30,
                "confirmed_after_first_minutes": None
                if after is None or first is None
                else (after - first) * 30,
                "full_follow_up_after_first": first is not None and first + 8 <= rows[-1]["tick"],
                "confirmed_without_feedback": hit is not None and (first is None or hit < first),
                "correct_at_end": bool(rows[-1]["states"][name]["scale"]) == target,
            }
        )
    times = [r["confirmed_minutes"] for r in hits if r["confirmed_minutes"] is not None]
    return {
        "sites": len(hits),
        "confirmed": len(times),
        "within_four_hours": sum(v <= 240 for v in times),
        "median_minutes_confirmed_only": float(np.median(times)) if times else None,
        "previously_correct": sum(r["correct_before"] for r in hits),
        "within_four_if_previously_correct": sum(
            r["correct_before"]
            and r["confirmed_minutes"] is not None
            and r["confirmed_minutes"] <= 240
            for r in hits
        ),
        "before_feedback": sum(r["confirmed_without_feedback"] for r in hits),
        "within_four_from_first": sum(
            r["confirmed_after_first_minutes"] is not None
            and r["confirmed_after_first_minutes"] <= 240
            for r in hits
        ),
        "full_follow_up_after_first": sum(r["full_follow_up_after_first"] for r in hits),
        "correct_at_end": sum(r["correct_at_end"] for r in hits),
        "details": hits,
    }


def stability(sites: Sites, clock: str, name: str, panel: str) -> Row:
    correct: list[bool] = []
    for panels in sites.values():
        rows = panels[panel]["streams"][clock][1:]
        correct.extend(bool(r["states"][name]["scale"]) == (panel == "always_on") for r in rows)
    return {"correct": sum(correct), "decisions": len(correct), "rate": float(np.mean(correct))}


def paired(values: list[float]) -> Row:
    a = np.asarray(values, dtype=float)
    ix = np.random.default_rng(512).integers(len(a), size=(10000, len(a)))
    return {
        "difference": float(a.mean()),
        "site_bootstrap95": np.percentile(a[ix].mean(1), [2.5, 97.5]).tolist(),
        "lower_sites": int((a < 0).sum()),
        "higher_sites": int((a > 0).sum()),
        "tied_sites": int((a == 0).sum()),
    }


def group(sites: Sites, clock: str, h: str, panels: tuple[str, ...]) -> Row:
    probes = {s: [r for p in panels for r in site[p]["probes"]] for s, site in sites.items()}
    scores = {
        s: {a: [forecast(r, clock, h, a) for r in rows] for a in ARMS} for s, rows in probes.items()
    }
    keys = next(iter(scores.values()))[PRIMARY][0]["metrics"].keys()
    means = {}
    by_site: dict[int, dict[str, dict[str, float]]] = {s: {} for s in sites}
    maxima = {}
    for arm in ARMS:
        for s in sites:
            by_site[s][arm] = {
                k: float(np.mean([f["metrics"][k] for f in scores[s][arm]])) for k in keys
            }
        means[arm] = {k: float(np.mean([by_site[s][arm][k] for s in sites])) for k in keys}
        maxima[arm] = max(f["metrics"]["worst_unit_change"] for s in sites for f in scores[s][arm])
    contrasts = {}
    for name, coeff in CONTRASTS.items():
        result: Row = {
            k: paired([sum(c * by_site[s][arm][k] for arm, c in coeff.items()) for s in sites])
            for k in MEASURES
        }
        if len(coeff) == 2:
            a, b = list(coeff)
            pairs = [(u, v) for s in sites for u, v in zip(scores[s][a], scores[s][b], strict=True)]
            result["choices"] = {
                "n": len(pairs),
                "different": sum(u["choice"] != v["choice"] for u, v in pairs),
                "improved": sum(u["metrics"]["regret"] < v["metrics"]["regret"] for u, v in pairs),
                "worsened": sum(u["metrics"]["regret"] > v["metrics"]["regret"] for u, v in pairs),
            }
        contrasts[name] = result
    return {
        "means": means,
        "contrasts": contrasts,
        "max_unit_change": maxima,
        "site_regret": {
            str(s): {a: v["regret"] for a, v in row.items()} for s, row in by_site.items()
        },
        "regret_by_tick": {
            str(t): {
                a: float(
                    np.mean(
                        [
                            forecast(r, clock, h, a)["metrics"]["regret"]
                            for rows in probes.values()
                            for r in rows
                            if r["tick"] == t
                        ]
                    )
                )
                for a in ARMS
            }
            for t in TICKS
        },
    }


def summarize(folder: Path) -> Row:
    sites = read_sites(folder)
    results: Row = {}
    for clock in CLOCKS:
        results[clock] = {
            "adaptation": {
                name: {
                    **{p: detection(sites, clock, name, p) for p in PANELS[:2]},
                    **{p: stability(sites, clock, name, p) for p in PANELS[2:]},
                }
                for name in ("interval", "shift", "batch", "linear")
            },
            **{
                h: {k: group(sites, clock, h, panels) for k, panels in GROUPS.items()}
                for h in HORIZONS
            },
        }
    primary = results["delayed"]["H8"]["switch"]
    states = results["delayed"]["adaptation"]["interval"]
    means = primary["means"]
    checks = {}
    for arm, test in (("frozen", "combined_vs_frozen"), ("shift_point", "combined_vs_shift")):
        ref = means[arm]["regret"]
        checks[test] = (
            ref > 0
            and means[PRIMARY]["regret"] <= 0.9 * ref
            and primary["contrasts"][test]["regret"]["site_bootstrap95"][1] < 0
        )
    checks["local"] = (
        means[PRIMARY]["worst_unit_change"] - means["frozen"]["worst_unit_change"] <= 5
    )
    for p in PANELS[:2]:
        checks[p] = states[p]["within_four_hours"] >= 0.75 * len(sites)
    for p in PANELS[2:]:
        checks[p] = states[p]["rate"] >= 0.90
    return {
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "protocol_sha256": sha((folder / "protocol.json").read_bytes()),
        "bootstrap": {"unit": "site", "draws": 10000, "seed": 512},
        "proposed_checks": checks,
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    payload = dump(summarize(args.results))
    with args.output.open("xb") as f:
        f.write(payload)
