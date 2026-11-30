"""Reproduce or rescore the matched A/B/C/D live H4 synthetic experiment."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.evaluate_latent_live_risk import factual_truth, summarize
from scripts.evaluate_latent_world import stats
from scripts.latent_bed_turnover_benchmark import check_stocks
from scripts.latent_joint_qualification import (
    ARMS,
    COHORTS,
    QualificationGate,
    run_site,
    scored_window,
    unit_mean_brier,
)
from scripts.replay_latent_shifts import TARGETS, score

OLD_EVIDENCE = (
    Path(__file__).resolve().parents[1]
    / "docs/decision_support/LATENT_LIVE_RISK_RESULTS/evidence.zip"
)


def json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False) + "\n"
    ).encode()


def pack(path: Path, records: Iterable[list[dict[str, Any]]]) -> None:
    with ZipFile(path, "x", compression=ZIP_DEFLATED) as archive:
        for site in records:
            info = ZipInfo(f"site-{site[0]['site']}.jsonl", (2026, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            archive.writestr(info, b"".join(json_bytes(case) for case in site))


def verify_case(
    case: dict[str, Any], archives: dict[str, Any], gate: QualificationGate
) -> tuple[Array, int]:
    action, versions, catalog, frames = (
        case["executed"],
        case["arms"],
        case["archives"],
        case["frames"],
    )
    fixed, adaptive, joint = (archives[p] for p in ("frozen", "adaptive", "joint"))
    if action != ("clean-U0" if case["shift"] in (2, 5) else "no_op"):
        raise ValueError("Executed exposure differs from the fixed protocol")
    selection = gate.choose(datetime.fromisoformat(fixed["decision_at"]))
    if (
        selection != case["gate"]
        or versions["monitored"] != versions["shadow" if selection["use_candidate"] else "frozen"]
    ):
        raise ValueError("Served version does not match the prospective qualification record")
    if (
        fixed["model_version"] != 0
        or adaptive["graph_sha256"] != joint["graph_sha256"]
        or (
            joint["model_version"]
            and joint.get("heads_reference_graph_sha256") != joint["graph_sha256"]
        )
    ):
        raise ValueError("Invalid frozen, adaptive or recalibrated graph")
    if any(
        arc["forecast_id"] != fixed["forecast_id"]
        or arc["input_sha256"] != fixed["input_sha256"]
        or arc["bundle_id"] != identity
        or arc["issued_at"] != fixed["issued_at"]
        or arc["limits"] != fixed["limits"]
        or arc["unit_ids"] != fixed["unit_ids"]
        for identity, arc in catalog.items()
    ):
        raise ValueError("Unmatched live issue or incorrect bundle catalog")
    ids = fixed["unit_ids"]
    actual = np.asarray(case["actual"])
    y = np.array([[[f["wards"][u][k] for k in TARGETS] for u in ids] for f in frames])
    if not np.array_equal(y, actual[..., :3]):
        raise ValueError("Factual physical trajectory differs from the outcome receipt")
    initial, beds = np.asarray(fixed["observed_state"]), np.asarray(case["beds"])
    check_stocks(beds, initial, actual)
    examples_checked = 0
    for arc in catalog.values():
        for plan in arc["plans"]:
            examples = np.asarray(plan["examples"])
            check_stocks(beds, initial, examples.swapaxes(0, 1))
            examples_checked += len(examples)
    if case["shift"] == 2 and versions["shadow"] != versions["adaptive"]:
        raise ValueError("The shadow snapshot did not capture the adaptive bundle after two shifts")
    if ("shadow" in versions) != (case["shift"] >= 2):
        raise ValueError("Unexpected shadow issue in the fixed protocol")
    return y, examples_checked


def cohort_metrics(
    cases: list[dict[str, Any]], sites: range, old: dict[tuple[str, str], bytes]
) -> dict[str, Any]:
    expected = [(s, i) for s in sites for i in range(8)]
    if [(v["site"], v["shift"]) for v in cases] != expected:
        raise ValueError("Incomplete or duplicated synthetic cohort")
    windows: dict[str, list[dict[str, Any]]] = {p: [] for p in ARMS}
    bands: dict[str, list[Array]] = {p: [] for p in ARMS}
    per_site: dict[str, list[Array]] = {p: [] for p in ARMS}
    counts: Counter[str] = Counter(
        decision_promote=0,
        decision_rollback=0,
        candidate_served=0,
        matched_historical_issues=0,
    )
    for site in sites:
        site_cases = [c for c in cases if c["site"] == site]
        gate = QualificationGate()
        archive_rows: dict[str, list[dict[str, Any]]] = {p: [] for p in ARMS}
        truths: dict[str, list[dict[str, Any]]] = {p: [] for p in ARMS}
        for case in site_cases:
            versions, catalog, frames, action = (
                case["arms"],
                case["archives"],
                case["frames"],
                case["executed"],
            )
            archives = {p: catalog[v] for p, v in versions.items()}
            y, example_count = verify_case(case, archives, gate)
            counts["archived_example_trajectories"] += example_count
            counts["factual_trajectories"] += 1
            selection = case["gate"]
            counts["decision_" + selection["decision"]] += 1
            counts["candidate_served"] += int(selection["use_candidate"])
            if "shadow" in archives:
                gate.record(
                    scored_window(archives["frozen"], action, frames),
                    scored_window(archives["shadow"], action, frames),
                    datetime.fromisoformat(frames[-1]["available_at"]),
                )
            for p in ARMS:
                arc = archives[p]
                truth = factual_truth(arc, action, frames)
                archive_rows[p].append(arc)
                truths[p].append(truth)
                plan = next(v for v in arc["plans"] if v["id"] == action)
                lo, hi = np.asarray(plan["lower90"]), np.asarray(plan["upper90"])
                if not (
                    lo.shape == hi.shape == y.shape
                    and np.isfinite([lo, hi]).all()
                    and np.all(hi >= lo)
                ):
                    raise ValueError("Invalid archived prediction interval")
                bands[p].append(
                    np.stack((((lo <= y) & (y <= hi)).mean((0, 1)), (hi - lo).mean((0, 1))))
                )
                if old and p in ("frozen", "adaptive"):
                    for kind, record in (("archives", arc), ("outcomes", truth)):
                        if old[(f"{p}-{kind}", arc["forecast_id"])] != json_bytes(record):
                            raise ValueError(
                                "A/B evidence differs from the published two-arm study"
                            )
                    counts["matched_historical_issues"] += 1
        counts["sites_with_promotion"] += int(
            any(c["gate"]["decision"] == "promote" for c in site_cases)
        )
        for p in ARMS:
            result = score(archive_rows[p], truths[p], strict_live=True)
            rows = result["versioned_live_windows"]
            if result["scored"] != 8 or len(rows) != 8:
                raise ValueError("Strict live scoring lost a planned shift")
            if p != ARMS[0] and any(
                x["controls_sha256"] != y_["controls_sha256"]
                for x, y_ in zip(rows, windows[ARMS[0]][-8:], strict=True)
            ):
                raise ValueError("Executed controls differ across arms")
            windows[p].extend(rows)
            per_site[p].append(np.mean([unit_mean_brier(x) for x in rows], axis=0))
    report = summarize(windows)
    report["resources"] = list(TARGETS)
    report["audit"] = dict(sorted(counts.items()))
    for p in ARMS:
        coverage, width = np.mean(bands[p], axis=0)
        report["policies"][p].update(coverage90=coverage.tolist(), mean_width90=width.tolist())
    differences = {}
    for arm, reference in (
        ("monitored", "frozen"),
        ("monitored", "adaptive"),
        ("joint", "frozen"),
        ("joint", "adaptive"),
    ):
        delta = np.asarray(per_site[arm]) - np.asarray(per_site[reference])
        differences[f"{arm}_minus_{reference}"] = stats(list(delta))
    report["paired_brier"] = differences
    primary = differences["joint_minus_adaptive"]
    relative = -primary["mean"][1] / report["policies"]["adaptive"]["site_mean_brier"][1]
    report["occupancy_objective"] = {
        "relative_reduction": relative,
        "met": bool(relative >= 0.10 and primary["ci95"][1][1] < 0),
    }
    report["exploratory_h4_flow_balance"] = {
        "forecast_minus_observed": ["cumulative_admissions", "cumulative_exits", "occupied_beds"],
        "unit": "patients per ward at H4",
        "policies": {arm: flow_balance(cases, arm) for arm in ARMS},
    }
    return report


def flow_balance(cases: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    """Account for occupancy errors at all leads, then summarize the final lead by site."""
    sites: dict[int, list[Array]] = {}
    for case in cases:
        archive = case["archives"][case["arms"][arm]]
        plan = next(p for p in archive["plans"] if p["id"] == case["executed"])
        difference = np.asarray(plan["mean"]) - np.asarray(case["actual"])
        admissions = difference[..., 4].cumsum(axis=0)
        exits = difference[..., 5].cumsum(axis=0)
        if not np.allclose(difference[..., 1], admissions - exits, atol=1e-9, rtol=0):
            raise ValueError("Discrepancy between occupancy and cumulative factual flows")
        balance = np.stack((admissions[-1], exits[-1], difference[-1, :, 1]), axis=-1)
        sites.setdefault(case["site"], []).append(balance.mean(axis=0))
    return stats([np.mean(values, axis=0) for values in sites.values()])


def rescore(directory: Path) -> dict[str, Any]:
    old = {}
    with ZipFile(OLD_EVIDENCE) as previous:
        for p in ("frozen", "adaptive"):
            for kind in ("archives", "outcomes"):
                key = f"{p}-{kind}"
                for row in previous.read(key + ".jsonl").splitlines(keepends=True):
                    old[key, json.loads(row)["forecast_id"]] = row
    reports, hashes = {}, {}
    for name, sites in COHORTS.items():
        cases: list[dict[str, Any]] = []
        for start in range(sites.start, sites.stop, 8):
            path = directory / f"evidence-{start}-{start + 7}.zip"
            hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
            with ZipFile(path) as archive:
                expected = [f"site-{site}.jsonl" for site in range(start, start + 8)]
                if archive.namelist() != expected:
                    raise ValueError("Unexpected sites in evidence package")
                for member in expected:
                    cases.extend(json.loads(row) for row in archive.read(member).splitlines())
        reports[name] = cohort_metrics(cases, sites, old if name == "reproduction" else {})
    return {"primary_cohort": "replication", "cohorts": reports, "sha256": hashes}


def evaluate(output: Path, workers: int) -> None:
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp)
        export = root / "evidence"
        export.mkdir()
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for sites in COHORTS.values():
                for start in range(sites.start, sites.stop, 8):
                    records = pool.map(partial(run_site, directory=root), range(start, start + 8))
                    pack(export / f"evidence-{start}-{start + 7}.zip", records)
        result = rescore(export)
        (export / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        export.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--rescore", action="store_true")
    args = parser.parse_args()
    if args.rescore:
        measured = rescore(args.directory)
        if measured != json.loads((args.directory / "summary.json").read_text()):
            raise ValueError("Recalculated results differ from the published summary")
        print("Les deux cohortes, leurs archives et leurs scores ont été vérifiés.")
    else:
        evaluate(args.directory, args.workers)
