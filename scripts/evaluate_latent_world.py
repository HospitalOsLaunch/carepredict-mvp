"""Train, validate and score continuous latent graph dynamics on disjoint synthetic sites."""

from __future__ import annotations

import argparse
import json
from dataclasses import fields
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor

from hospitalos.latent_world.contract import ForecastRequest, physical
from hospitalos.latent_world.learning import (
    BOUNDS,
    OnlineWorld,
    Pack,
    Realization,
    conformity,
    encode_blob,
    train_batch,
)
from hospitalos.latent_world.model import GraphWorld
from scripts.latent_ward_stream import START, Batch, simulate_site

NAMES = ("graph", "no_action", "no_graph")
DOSES = (0.0, 0.25, 0.50, 0.75, 1.0)


def pack(b: Batch) -> tuple[Pack, Tensor, Tensor]:
    vals = [torch.as_tensor(getattr(b, f.name), dtype=torch.float32) for f in fields(b)[:8]]
    return tuple(vals[:6]), vals[6], vals[7]


def join(sites: range, n: int, stream: int) -> tuple[Pack, Tensor, Tensor]:
    rows = [pack(simulate_site(site, n, stream=stream)) for site in sites]
    return (
        tuple(torch.cat([x[0][k] for x in rows]) for k in range(6)),
        torch.cat([x[1] for x in rows]),
        torch.cat([x[2] for x in rows]),
    )


def fit(
    name: str, train: tuple[Pack, Tensor, Tensor], val: tuple[Pack, Tensor, Tensor]
) -> GraphWorld:
    torch.manual_seed(7143)
    model = GraphWorld(messages=name != "no_graph", actions=name != "no_action")
    opt = torch.optim.Adam(model.parameters(), lr=0.003)
    x, y, _ = train
    best = float("inf")
    rng = torch.Generator().manual_seed(73)
    for iteration in range(620):
        ix = torch.randint(len(y), (48,), generator=rng)
        train_batch(model, opt, tuple(v[ix] for v in x), y[ix])
        if iteration % 20 == 19:
            with torch.no_grad():
                residual = (model(*val[0], BOUNDS) - val[1]) * y.new_tensor([1.0, 1.4, 2.5])
                error = float(residual.square().mean())
            if error < best:
                best = error
                weights = {k: v.detach().clone() for k, v in model.state_dict().items()}
    model.load_state_dict(weights)
    return model.eval()


def stats(values: list[Any]) -> dict[str, Any]:
    a = np.asarray(values)
    rng = np.random.default_rng(734)
    samples = a[rng.integers(0, len(a), (3000, len(a)))].mean(1)
    return {
        "mean": a.mean(0).tolist(),
        "ci95": np.quantile(samples, [0.025, 0.975], axis=0).tolist(),
    }


def cost(y: Tensor) -> Tensor:
    # The decision objective is waiting patient-minutes, trapezoidal convention
    # with common origin term omitted, identical for all candidate plans.
    return 30 * y[..., 0].sum((1, 2)) - 15 * y[:, -1, :, 0].sum(1)


def evaluate(models: dict[str, GraphWorld], bands: Tensor) -> dict[str, Any]:
    scores: dict[str, dict[str, list[Any]]] = {n: {} for n in (*models, "persistence")}

    def save(n: str, k: str, v: Tensor) -> None:
        scores[n].setdefault(k, []).append(v.detach().tolist())

    for site in range(300, 316):
        predictions: dict[str, list[Tensor]] = {n: [] for n in scores}
        truths = []
        for dose in DOSES:
            b = simulate_site(site, 32, stream=44, dose=dose)
            x, y, beds = pack(b)
            truths.append(physical(y, beds))
            for name in scores:
                with torch.no_grad():
                    norm = (
                        models[name](*x, BOUNDS)
                        if name in models
                        else x[0][:, -1:, :, :3].expand_as(y)
                    )
                predictions[name].append(physical(norm, beds))
                if dose == 0:
                    save(
                        name, "no_op_mae", (predictions[name][0] - truths[0]).abs().mean((0, 1, 2))
                    )
                    if name == "graph":
                        save(
                            name,
                            "coverage90",
                            ((norm - y).abs() <= bands[None, :, None]).float().mean((0, 1, 2)),
                        )
        labels = torch.stack([cost(y) for y in truths])
        for name, pr in predictions.items():
            save(
                name,
                "dose_contrast_mae",
                torch.stack(
                    [
                        ((p - pr[0]) - (y - truths[0])).abs().mean((0, 1, 2))
                        for p, y in zip(pr[1:], truths[1:], strict=True)
                    ]
                ).mean(0),
            )
            selected = torch.stack([cost(p) for p in pr]).argmin(0)
            save(
                name,
                "regret_patient_minutes",
                (labels.gather(0, selected[None])[0] - labels.min(0).values).mean(),
            )
    res = {name: {k: stats(v) for k, v in metrics.items()} for name, metrics in scores.items()}
    contrasts = {
        name: {
            k: stats((np.asarray(scores["graph"][k]) - np.asarray(scores[name][k])).tolist())
            for k in ("no_op_mae", "dose_contrast_mae", "regret_patient_minutes")
        }
        for name in ("persistence", "no_graph", "no_action")
    }
    return {"models": res, "graph_minus_reference": contrasts}


def online(
    ckpt: Path, directory: Path, *, sites: range = range(500, 508), alternating: bool = False
) -> dict[str, Any]:
    obs = []
    retention = []
    coverage = []
    widths = []
    by_regime: dict[str, list[Any]] = {"raised": [], "ordinary": []}
    for s in sites:
        db = OnlineWorld(directory / f"online-{s}.db", ckpt)
        fixed = OnlineWorld(directory / f"fixed-{s}.db", ckpt)
        changed = simulate_site(s, 26, stream=88, drift=True)
        ordinary = simulate_site(s, 26, stream=89) if alternating else None
        retained = simulate_site(s, 8, stream=85)
        site = []
        covered = []
        width = []
        regime_scores: dict[str, list[Any]] = {key: [] for key in by_regime}
        for i in range(26):
            raised = ordinary is None or (i // 6) % 2 == 0
            b = changed if raised or ordinary is None else ordinary
            at = START + timedelta(days=20 + i)
            origin = b.origin(i, s, at)
            req = ForecastRequest(origin=origin, action=b.moves(i, b.action))
            predictions = [obj.forecast(req, req.origin.at) for obj in (fixed, db)]
            target = b.target[i] * b.beds[i, None, :, None] * np.array([1, 1, 30])
            covered.append(
                [
                    (
                        (np.asarray(p["lower90"]) <= target) & (target <= np.asarray(p["upper90"]))
                    ).mean((0, 1))
                    for p in predictions
                ]
            )
            site.append([np.abs(np.asarray(p["mean"]) - target).mean((0, 1)) for p in predictions])
            width.append(
                [
                    (np.asarray(p["upper90"]) - np.asarray(p["lower90"])).mean((0, 1))
                    for p in predictions
                ]
            )
            regime_scores["raised" if raised else "ordinary"].append(covered[-1])
            receipt = Realization(
                forecast_id=predictions[1]["forecast_id"],
                executed=req,
                trajectory=tuple(
                    {w.id: tuple(row[n]) for n, w in enumerate(origin.wards)} for row in target
                ),
                available_at=at + timedelta(hours=4, minutes=15),
            )
            db.update(receipt, receipt.available_at)
        widths.append(np.mean(width, axis=0))
        for regime, values in regime_scores.items():
            if values:
                by_regime[regime].append(np.mean(values, axis=0))
        obs.append(np.mean(site, axis=0))
        coverage.append(np.mean(covered, axis=0))
        old = []
        for i in range(8):
            req = ForecastRequest(
                origin=retained.origin(i, s, START + timedelta(days=50 + i)),
                action=retained.moves(i, retained.action),
            )
            target = retained.target[i] * retained.beds[i, None, :, None] * np.array([1, 1, 30])
            old.append(
                [
                    np.abs(np.asarray(obj.forecast(req, req.origin.at)["mean"]) - target).mean(
                        (0, 1)
                    )
                    for obj in (fixed, db)
                ]
            )
        retention.append(np.mean(old, axis=0))

    def results(vals: list[Any]) -> dict[str, Any]:
        a = np.asarray(vals)
        return {
            "fixed": stats(a[:, 0].tolist()),
            "adaptive": stats(a[:, 1].tolist()),
            "adaptive_minus_fixed": stats((a[:, 1] - a[:, 0]).tolist()),
        }

    return {
        "drift": results(obs),
        "retention": results(retention),
        "drift_coverage90": results(coverage),
        "interval_width": results(widths),
        "coverage_by_regime": {k: results(v) for k, v in by_regime.items() if v},
    }


def main() -> None:
    import tempfile

    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--output", type=Path, help="Run the full held-out study and write its metrics"
    )
    mode.add_argument(
        "--prepare-cockpit",
        action="store_true",
        help="Prepare the local graph and context heads on synthetic data",
    )
    p.add_argument(
        "--checkpoint",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "src/hospitalos/latent_world/synthetic_initial.pt",
    )
    args = p.parse_args()
    torch.set_num_threads(1)
    train = join(range(32), 64, 11)
    val = join(range(100, 108), 24, 15)
    models = {}
    for n in ("graph",) if args.prepare_cockpit else NAMES:
        print("Training", n, flush=True)
        models[n] = fit(n, train, val)
    calibration = join(range(200, 212), 24, 21)
    with torch.no_grad():
        bands = conformity(models["graph"](*calibration[0], BOUNDS), calibration[1])
    anchors = [
        (tuple(t[k : k + 4].clone() for t in train[0]), train[1][k : k + 4].clone())
        for k in range(0, len(train[1]), 256)
    ]
    args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
    blob = encode_blob(
        {
            "weights": models["graph"].state_dict(),
            "bands": bands,
            "trained_until": "2025-12-31T00:00:00+00:00",
            "anchors": anchors,
        }
    )
    with tempfile.TemporaryDirectory(dir=args.checkpoint.parent) as tmpdir:
        pending = Path(tmpdir) / "checkpoint"
        pending.write_bytes(blob)
        if args.prepare_cockpit:
            from scripts.latent_action_flow import fit_action_heads
            from scripts.latent_bed_turnover_data import fit_turnover_heads
            from scripts.latent_flow_benchmark import fit_calibrated_heads

            contextual = Path(tmpdir) / "heads"
            fitted = fit_calibrated_heads(models["graph"])
            fitted["turnover_readouts"] = fit_turnover_heads(models["graph"])
            fitted["action_flow"] = fit_action_heads(models["graph"], fitted)
            contextual.write_text(json.dumps(fitted, indent=2, allow_nan=False) + "\n")
            contextual.replace(args.checkpoint.with_name("flow_stay_weights.json"))
        pending.replace(args.checkpoint)
    if args.prepare_cockpit:
        return
    print("Held-out rollouts", flush=True)
    report = {
        "targets": ["queue_patients", "occupied_beds", "nursing_backlog_minutes"],
        "train_episodes": 2048,
        "test_sites": 16,
        "test_origins": 512,
        "doses": DOSES,
        "synthetic": True,
        **evaluate(models, bands),
    }
    from scripts.latent_main_comparison import comparison

    report["main_supported_baseline"] = comparison(models["graph"])
    print("Prequential stream", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        report["continual"] = online(args.checkpoint, Path(tmp))
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
