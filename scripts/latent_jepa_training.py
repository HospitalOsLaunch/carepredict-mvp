"""Fit the prespecified two-scale challengers on the same factual trajectories as main."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from torch import Tensor

from hospitalos.latent_world.jepa import HierarchicalWorld
from hospitalos.latent_world.learning import BOUNDS
from scripts.evaluate_latent_world import join
from scripts.latent_flow_benchmark import fit_calibrated_heads

# Values are initialization seed, cross-unit messages, and inherited latent exposures.
VARIANTS = {
    "jepa": (7143, True, True),
    "jepa_seed8143": (8143, True, True),
    "jepa_seed9143": (9143, True, True),
    "jepa_no_network": (7143, False, True),
    "jepa_no_latent_commitments": (7143, True, False),
}


def train_variant(name: str, directory: Path) -> None:
    torch.set_num_threads(1)
    seed, messages, commitments = VARIANTS[name]
    torch.manual_seed(seed)
    model = HierarchicalWorld(messages=messages, commitments=commitments)
    x, y, _ = join(range(32), 64, 11)
    validation, target, _ = join(range(100, 108), 24, 15)
    optimizer = torch.optim.Adam(model.parameters(), lr=0.003)
    sampler = torch.Generator().manual_seed(73)
    best = float("inf")
    selected = 0
    state: dict[str, Tensor] = {}
    for step in range(1, 621):
        ix = torch.randint(len(y), (48,), generator=sampler)
        optimizer.zero_grad()
        loss = model.objective(tuple(v[ix] for v in x), y[ix], BOUNDS)
        torch.autograd.backward(loss)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
        optimizer.step()
        model.update_targets()
        if step % 20 == 0:
            with torch.inference_mode():
                error = (model(*validation, BOUNDS) - target) * y.new_tensor([1.0, 1.4, 2.5])
                score = float(error.square().mean())
            if score < best:
                best, selected = score, step
                state = {k: v.detach().clone() for k, v in model.state_dict().items()}
    model.load_state_dict(state)
    model.eval()
    with torch.inference_mode():
        embedding = model.target_observation(target).flatten(0, 2)
        spread = float(embedding.std(0).mean())
    artifact = {
        "variant": name,
        "weights": state,
        "heads_json": json.dumps(fit_calibrated_heads(model), allow_nan=False),
        "selected_step": selected,
        "validation_weighted_mse": best,
        "validation_target_embedding_mean_sd": spread,
    }
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as work:
        tmp = Path(work) / "model.pt"
        torch.save(artifact, tmp)
        tmp.replace(directory / f"{name}.pt")
    print(f"{name}: selected iteration {selected}, validation MSE {best:.6f}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-dir", required=True, type=Path)
    p.add_argument("--workers", type=int, default=1)
    args = p.parse_args()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(train_variant, VARIANTS, [args.output_dir] * len(VARIANTS)))


if __name__ == "__main__":
    main()
