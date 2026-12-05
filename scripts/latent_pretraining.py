"""MAIN-H4-08. Paired synthetic development only. No live model writes."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from dataclasses import asdict, dataclass
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor

from hospitalos.latent_world.contract import path_tensors
from hospitalos.latent_world.learning import (
    BOUNDS,
    Pack,
    conformity,
    encode_blob,
    load_net,
    model_payload,
)
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import check_coefficients, endpoints
from scripts.evaluate_latent_world import pack
from scripts.latent_action_flow import fit_action_heads
from scripts.latent_bed_turnover_data import fit_turnover_heads, turnover_fit_cases
from scripts.latent_flow_benchmark import fit_calibrated_heads
from scripts.latent_pretraining_data import DEV, SELECT, TRAIN, extra_cases, request, truth
from scripts.latent_ward_stream import simulate_site

VERSION = "MAIN-H4-08/v1"
GRAPH = "synthetic_initial.pt"
HEADS = "flow_stay_weights.json"
SCALE = (1.0, 1.4, 2.5)


@dataclass(frozen=True)
class Protocol:
    train: tuple[int, ...] = tuple(range(8100, 8132))
    select: tuple[int, ...] = tuple(range(8200, 8208))
    calibrate: tuple[int, ...] = tuple(range(8300, 8312))
    diagnose: tuple[int, ...] = tuple(range(8400, 8408))
    updates: int = 620
    contrast: float = 1.0
    seed: int = 7143

    def __post_init__(self) -> None:
        groups = (self.train, self.select, self.calibrate, self.diagnose)
        ids = sum(groups, ())
        if not all(groups) or len(ids) != len(set(ids)) or not all(8100 <= i < 8500 for i in ids):
            raise ValueError("Require distinct nonempty development site partitions")
        if not 1 <= self.updates <= 620 or not 0 <= self.contrast <= 10:
            raise ValueError("Invalid development budget or contrast")


@dataclass(frozen=True)
class Pairs:
    x: Pack
    factual: Tensor
    control: Tensor
    beds: Tensor


def paired(sites: tuple[int, ...], n: int, stream: int) -> Pairs:
    xs = []
    ys = []
    controls = []
    capacities = []
    for site in sites:
        x, y, beds = pack(simulate_site(site, n, stream=stream, paired_arrivals=True))
        z, base, _ = pack(simulate_site(site, n, stream=stream, dose=0.0, paired_arrivals=True))
        if torch.count_nonzero(z[4]) or any(not torch.equal(x[i], z[i]) for i in (0, 1, 2, 3, 5)):
            raise ValueError("Unpaired synthetic origins or inherited commitments")
        xs.append(x)
        ys.append(y)
        controls.append(base)
        capacities.append(beds)
    return Pairs(
        tuple(torch.cat(v) for v in zip(*xs, strict=True)),
        torch.cat(ys),
        torch.cat(controls),
        torch.cat(capacities),
    )


def operational_pairs(sites: range, shifts_per_site: int) -> Pairs:
    # Only nursing moves are observable to GraphWorld. Hold the dispatch policy
    # fixed here. Priority contrasts belong to the downstream physical simulator.
    xs = []
    treated: list[Tensor] = []
    control: list[Tensor] = []
    capacities = []
    for site in sites:
        if site not in (*TRAIN, *SELECT):
            raise ValueError("Invalid operational training partition")
        for shift in range(shifts_per_site):
            req = request(site, True, shift)
            move = next((p for p in req.plans if p.id == "nurse"), None)
            x, bounds = path_tensors(req.origin, move.moves if move else (), endpoints(req))
            if bounds != BOUNDS:
                raise ValueError("Unexpected integration grid")
            beds = torch.tensor([[w.beds for w in req.origin.wards]], dtype=torch.float32)
            units = beds[:, None, :, None] * beds.new_tensor([1, 1, 30])
            seed = 2000000 + site * 10 + shift
            xs.append(x)
            capacities.append(beds)
            for action, target in ((move, treated), (None, control)):
                path = truth(req, site, seed, None, action)[0]
                target.append(torch.tensor(path[None, ..., :3], dtype=torch.float32) / units)
    return Pairs(
        tuple(torch.cat(v) for v in zip(*xs, strict=True)),
        torch.cat(treated),
        torch.cat(control),
        torch.cat(capacities),
    )


def predict(net: GraphWorld, x: Pack) -> tuple[Tensor, Tensor]:
    control = (*x[:4], torch.zeros_like(x[4]), x[5])
    both = tuple(torch.cat((a, b)) for a, b in zip(x, control, strict=True))
    y = net(*both, BOUNDS)
    return y[: len(y) // 2], y[len(y) // 2 :]


def objective(a: Tensor, b: Tensor, y: Tensor, z: Tensor, contrast: float) -> Tensor:
    scale = y.new_tensor(SCALE)
    ea, eb = (a - y) * scale, (b - z) * scale
    return (ea.square().mean() + eb.square().mean()) / 2 + contrast * (ea - eb).square().mean()


def train(
    protocol: Protocol, data: Pairs, val: Pairs, operational: Pairs, local_val: Pairs
) -> tuple[GraphWorld, int]:
    torch.manual_seed(protocol.seed)
    net = GraphWorld()
    opt = torch.optim.Adam(net.parameters(), lr=0.003)
    rng = torch.Generator().manual_seed(73)
    best = float("inf")
    chosen = 0
    state = {}
    for step in range(1, protocol.updates + 1):
        batch = operational if step % 4 == 0 else data
        ix = torch.randint(len(batch.factual), (48,), generator=rng)
        opt.zero_grad()
        loss = objective(
            *predict(net, tuple(v[ix] for v in batch.x)),
            batch.factual[ix],
            batch.control[ix],
            protocol.contrast,
        )
        torch.autograd.backward(loss)
        torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0, error_if_nonfinite=True)
        opt.step()
        if step % 20 == 0 or step == protocol.updates:
            with torch.no_grad():
                # Identical selection criterion for the contrast ablation.
                score = sum(
                    weight * float(objective(*predict(net, d.x), d.factual, d.control, 1.0))
                    for weight, d in ((0.75, val), (0.25, local_val))
                )
            if score < best:
                best, chosen = score, step
                state = {k: v.detach().clone() for k, v in net.state_dict().items()}
    return load_net(state), chosen


@torch.no_grad()
def metrics(net: GraphWorld, data: Pairs, bands: Tensor) -> dict[str, Any]:
    a, b = predict(net, data.x)
    units = data.beds[:, None, :, None] * a.new_tensor([1, 1, 30])
    error = a - data.factual
    delta = error - (b - data.control)
    return {
        "origins": len(a),
        "channels": ["waiting_patients", "occupied_beds", "nursing_minutes"],
        "mae": (error * units).abs().mean((0, 1, 2)).tolist(),
        "effect_mae": (delta * units).abs().mean((0, 1, 2)).tolist(),
        "zero_effect_mae": ((data.factual - data.control) * units).abs().mean((0, 1, 2)).tolist(),
        "coverage90_first_unit": (error[:, :, 0].abs() <= bands).float().mean((0, 1)).tolist(),
    }


def dump(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def load_pair(folder: Path) -> tuple[GraphWorld, dict[str, Any]]:
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if manifest["protocol"] != VERSION or manifest["scope"] != "synthetic_development":
        raise ValueError("Unexpected training contract")
    blobs = {k: (folder / k).read_bytes() for k in (GRAPH, HEADS)}
    if {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()} != manifest["sha256"]:
        raise ValueError("Graph and heads do not match this manifest")
    weights = json.loads(blobs[HEADS])
    check_coefficients(weights)
    return load_net(model_payload(blobs[GRAPH])["weights"]), weights


def source_hashes() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    sources = sorted(
        [
            *(root / "scripts").glob("*latent*.py"),
            *(root / "src/hospitalos/latent_world").glob("*.py"),
        ]
    )
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}


def build(output: Path, protocol: Protocol) -> None:
    from scripts.latent_pretraining_checks import evaluate

    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    train_set = paired(protocol.train, 64, 11)
    selection = paired(protocol.select, 24, 15)
    net, step = train(
        protocol, train_set, selection, operational_pairs(TRAIN, 8), operational_pairs(SELECT, 4)
    )
    calibration = paired(protocol.calibrate, 24, 21)
    with torch.no_grad():
        bands = conformity(predict(net, calibration.x)[0], calibration.factual)
    anchors = [
        (tuple(v[i : i + 4].clone() for v in train_set.x), train_set.factual[i : i + 4].clone())
        for i in range(0, len(train_set.factual), 256)
    ]
    graph = encode_blob(
        {
            "weights": net.state_dict(),
            "bands": bands,
            "anchors": anchors,
            "trained_until": "2026-04-30T00:00:00+00:00",
        }
    )
    # Always refit every dependent readout against the selected graph.
    heads = fit_calibrated_heads(net)
    cases, extra = extra_cases(net)
    heads["turnover_readouts"] = fit_turnover_heads(net, chain(turnover_fit_cases(), cases))
    heads["action_flow"] = fit_action_heads(net, heads, extra=extra)
    blobs = {GRAPH: graph, HEADS: dump(heads)}
    manifest = {
        "protocol": VERSION,
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "settings": asdict(protocol),
        "selected_step": step,
        "torch": str(torch.__version__),
        "numpy": np.__version__,
        "scipy": version("scipy"),
        "source_sha256": source_hashes(),
        "paired_graph": {
            "streams": [11, 15, 21, 29],
            "origins_per_site": [64, 24, 24, 24],
            "scale": SCALE,
            "batch_pairs": 48,
            "selection_contrast": 1.0,
            "operational_every": 4,
            "operational_shifts_per_site": [8, 4],
            "selection_weights": [0.75, 0.25],
        },
        "head_sites": {
            "flow_and_stay": list(range(20, 32)),
            "stay_calibration": list(range(63, 75)),
            "turnover": list(range(2000, 2016)),
            "actions": list(range(2400, 2416)),
            "integrated_train": list(TRAIN),
            "integrated_selection": list(SELECT),
            "integrated_diagnostic": list(DEV),
        },
        "clock": "synthetic scenario dates only",
        "local_at_replay": ["delay_learning", "resource_learning"],
        "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()},
    }
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "candidate"
        stage.mkdir()
        for name, blob in blobs.items():
            (stage / name).write_bytes(blob)
        (stage / "manifest.json").write_bytes(dump(manifest))
        restored, weights = load_pair(stage)
        report = {
            "graph": metrics(restored, paired(protocol.diagnose, 24, 29), bands),
            "cockpit": evaluate(restored, weights),
        }
        (stage / "diagnostics.json").write_bytes(dump(report))
        manifest["diagnostics_sha256"] = hashlib.sha256(
            (stage / "diagnostics.json").read_bytes()
        ).hexdigest()
        (stage / "manifest.json").write_bytes(dump(manifest))
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--without-contrast", action="store_true")
    args = parser.parse_args()
    torch.set_num_threads(1)
    build(args.output, Protocol(contrast=0.0 if args.without_contrast else 1.0))
