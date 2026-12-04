"""Rebuild the historical synthetic reference in isolation and compare offline candidates."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import torch

from hospitalos.latent_world.learning import load_net, model_payload
from hospitalos.latent_world.scenarios import explore
from scripts.latent_pretraining import (
    GRAPH,
    HEADS,
    Protocol,
    dump,
    load_pair,
    metrics,
    paired,
    source_hashes,
)
from scripts.latent_pretraining_checks import evaluate
from scripts.latent_pretraining_data import DEV, request


def reference(folder: Path) -> dict[str, Any]:
    graph = folder / GRAPH
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.evaluate_latent_world",
            "--prepare-cockpit",
            "--checkpoint",
            str(graph),
        ],
        check=True,
        stdout=sys.stderr,
    )
    payload = model_payload(graph.read_bytes())
    net = load_net(payload["weights"])
    return {
        "graph": metrics(net, paired(Protocol().diagnose, 24, 29), payload["bands"]),
        "cockpit": evaluate(net, json.loads((folder / HEADS).read_bytes())),
    }


def candidate(folder: Path, contrast: float) -> dict[str, Any]:
    net, heads = load_pair(folder)
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if manifest["source_sha256"] != source_hashes():
        raise ValueError("Rebuild candidates with the same generator and evaluation code")

    if manifest["settings"] != json.loads(dump(asdict(Protocol(contrast=contrast)))):
        raise ValueError("Unexpected experiment arm")
    report = (folder / "diagnostics.json").read_bytes()
    if hashlib.sha256(report).hexdigest() != manifest["diagnostics_sha256"]:
        raise ValueError("Changed diagnostics")
    replay = explore(request(DEV.start, False), net, 0, heads)
    if replay["selected_plan"] != "no_op" or replay["review_plan_id"] is not None:
        raise ValueError("Shared replay must stay comparison-only")
    return json.loads(report)  # type: ignore[no-any-return]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--without-contrast", required=True, type=Path)
    args = parser.parse_args()
    torch.set_num_threads(1)
    results = {
        "candidate": candidate(args.candidate, 1.0),
        "without_contrast": candidate(args.without_contrast, 0.0),
    }
    with tempfile.TemporaryDirectory() as tmp:
        results["main_recipe"] = reference(Path(tmp))
    print(dump(results).decode())
