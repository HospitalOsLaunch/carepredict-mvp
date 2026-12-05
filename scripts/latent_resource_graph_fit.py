"""Fit resource messages on frozen MAIN-H4-08 states. Development only."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import torch
from torch import Tensor
from torch.nn import functional as F

from hospitalos.latent_world.contract import Move, physical
from hospitalos.latent_world.learning import decode_blob, encode_blob, load_net
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.resource_graph import VERSION, Inputs, ResourceGraph, encode, stack
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, check_coefficients, latent_path
from scripts.latent_bed_turnover_data import fit_paths
from scripts.latent_pretraining import Protocol, dump, load_pair, source_hashes
from scripts.latent_resource_training_data import SELECT, TRAIN, Plan, plans, read, request, split

SEEDS = (409, 410, 411)
STEPS = 320


@dataclass
class Example:
    req: ScenarioRequest
    plan: Plan
    paths: Array
    risk: Array
    reference: int


def examples(folder: Path, sites: range) -> list[Example]:
    records: list[Example] = []
    for site in sites:
        if site not in (*TRAIN, *SELECT):
            raise ValueError("Diagnostic sites cannot enter fitting")
        for e in range(split(site)[0]):
            req = request(site, e)
            paths, risk = read(folder, site, e, req)
            start = len(records)
            for i, p in enumerate(plans(req)):
                records.append(Example(req, p, paths[:, i], risk[:, i], start))
    return records


class Batch(NamedTuple):
    x: Inputs
    stocks: Tensor
    risk: Tensor
    reference: Tensor
    beds: Tensor


def batch(rows: list[Example]) -> Batch:
    x = stack([encode(r.req, r.plan.moves, r.plan.cleaning, r.plan.priority) for r in rows])
    beds = torch.tensor([[w.beds for w in r.req.origin.wards] for r in rows], dtype=torch.float32)
    units = beds[:, None, :, None] * beds.new_tensor([1.0, 1.0, 30.0])
    stocks = torch.tensor(np.stack([r.paths.mean(0)[..., :3] for r in rows]), dtype=torch.float32)
    risk = torch.tensor(np.stack([r.risk.mean(0) for r in rows]), dtype=torch.float32)
    return Batch(x, stocks / units, risk, torch.tensor([r.reference for r in rows]), beds)


def take(x: Inputs, ix: Tensor) -> Inputs:
    return Inputs(*(t[ix] for t in x))


def loss(net: ResourceGraph, data: Batch, ix: Tensor) -> Tensor:
    pairs = torch.cat((ix, data.reference[ix]))
    outputs: tuple[Tensor, Tensor] = net(take(data.x, pairs))
    y, logits = outputs
    residual = (y - data.stocks[pairs]) * y.new_tensor([1.0, 1.4, 2.5])
    a, b = residual.chunk(2)
    return (
        residual.square().mean()
        + 2 * (a - b).square().mean()
        + 0.03 * F.binary_cross_entropy_with_logits(logits, data.risk[pairs])
    )


def train(
    base: GraphWorld,
    train_set: Batch,
    selection: Batch,
    seed: int,
    topology_only: bool,
    steps: int = STEPS,
) -> tuple[ResourceGraph, int, float]:
    torch.manual_seed(seed)
    net = ResourceGraph(base, topology_only=topology_only)
    params = [p for p in net.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=0.003)
    rng = torch.Generator().manual_seed(seed + 1)
    best = float("inf")
    state = {}
    chosen = 0
    for step in range(1, steps + 1):
        ix = torch.randint(len(train_set.stocks), (16,), generator=rng)
        opt.zero_grad()
        torch.autograd.backward(loss(net, train_set, ix))
        torch.nn.utils.clip_grad_norm_(params, 2.0, error_if_nonfinite=True)
        opt.step()
        if step % 20 == 0 or step == steps:
            with torch.no_grad():
                value = float(loss(net, selection, torch.arange(len(selection.stocks))))
            if value < best:
                best, chosen = value, step
                state = {k: v.detach().clone() for k, v in net.state_dict().items()}
    net.load_state_dict(state)
    return net.eval(), chosen, best


def cases(
    rows: list[Example], forecasts: Array
) -> Iterator[tuple[ScenarioRequest, tuple[Move, ...], Array, Array]]:
    neutral = {
        (r.reference, r.plan.moves): i
        for i, r in enumerate(rows)
        if not r.plan.priority and not r.plan.cleaning
    }
    for row, pred in zip(rows, forecasts, strict=True):
        ref = neutral[row.reference, row.plan.moves]
        for path, baseline in zip(row.paths, rows[ref].paths, strict=True):
            # Same gate as the physical replay, applied to the training targets.
            changed = np.logical_or.accumulate(
                np.any(path[..., 5:7] != baseline[..., 5:7], axis=(1, 2))
            )
            yield (
                row.req,
                row.plan.moves,
                path,
                np.where(changed[:, None, None], pred, forecasts[ref]),
            )


def refit(rows: list[Example], pred: Array, heads: dict[str, Any]) -> dict[str, Any]:
    # Keep only readouts fitted on these paths. Stale action heads must not
    # silently be paired with a changed graph.
    return {
        **{k: v for k, v in heads.items() if k not in ("turnover_readouts", "action_flow")},
        "turnover_readouts": fit_paths(cases(rows, pred), ("full_state", "no_latent")),
    }


def save(path: Path, payload: dict[str, Any]) -> str:
    blob = encode_blob(payload)
    with path.open("xb") as f:
        f.write(blob)
    return hashlib.sha256(blob).hexdigest()


def restore(folder: Path, name: str) -> tuple[GraphWorld, dict[str, Any], ResourceGraph | None]:
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if manifest["method"] != VERSION or name not in manifest["sha256"]:
        raise ValueError("Unknown resource graph experiment")
    blob = (folder / (name + ".pt")).read_bytes()
    if hashlib.sha256(blob).hexdigest() != manifest["sha256"][name]:
        raise ValueError("Candidate fingerprint mismatch")
    payload = decode_blob(blob)
    weights = json.loads(payload["heads"])
    check_coefficients(weights)
    base = load_net(payload["base"])
    if name == "refit":
        return base, weights, None
    net = ResourceGraph(base, topology_only=payload["topology_only"])
    expected = {k for k in net.state_dict() if not k.startswith("base.")}
    if set(payload["adapter"]) != expected or not all(
        torch.isfinite(t).all() for t in payload["adapter"].values()
    ):
        raise ValueError("Invalid message parameters")
    net.load_state_dict({**net.state_dict(), **payload["adapter"]})
    net.bind(weights)
    return net.base, weights, net.eval()


def fit(folder: Path, previous: Path, output: Path) -> None:
    base, heads = load_pair(previous)
    parent = json.loads((previous / "manifest.json").read_bytes())
    if dump(parent["settings"]) != dump(asdict(Protocol())):
        raise ValueError("Use the MAIN-H4-08 contrast candidate")
    output.mkdir(parents=True, exist_ok=False)
    rows = examples(folder, TRAIN)
    data = batch(rows)
    selection = batch(examples(folder, SELECT))
    hashes = {}
    selected = {}
    pred = np.stack([latent_path(base, r.req, r.plan.moves) for r in rows])
    hashes["refit"] = save(
        output / "refit.pt",
        {"base": base.state_dict(), "heads": dump(refit(rows, pred, heads)).decode()},
    )
    for seed in SEEDS:
        for masked in (True, False):
            name = ("topology" if masked else "resources") + f"-{seed}"
            net, step, value = train(base, data, selection, seed, masked)
            with torch.no_grad():
                y, _ = net(data.x)
                pred = physical(y, data.beds).numpy().astype(float)
            weights = refit(rows, pred, heads)
            selected[name] = {"step": step, "selection_loss": value}
            hashes[name] = save(
                output / (name + ".pt"),
                {
                    "base": base.state_dict(),
                    "adapter": {
                        k: v for k, v in net.state_dict().items() if not k.startswith("base.")
                    },
                    "heads": dump(weights).decode(),
                    "topology_only": masked,
                },
            )
            print(name, step, value, flush=True)
    manifest = {
        "method": VERSION,
        "scope": "synthetic_development",
        "G2": "NO_GO",
        "parent": parent["sha256"],
        "source_sha256": source_hashes(),
        "sha256": hashes,
        "training_sites": list(TRAIN),
        "selection_sites": list(SELECT),
        "updates": STEPS,
        "seeds": SEEDS,
        "primary_seed": SEEDS[0],
        "selected": selected,
        "torch": str(torch.__version__),
    }
    (output / "manifest.json").write_bytes(dump(manifest))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "previous", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    fit(args.data, args.previous, args.output)
