"""Audit synthetic data and reconstruct both model posteriors without the ledger."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path

import numpy as np

from hospitalos.latent_world.regime import ACTIVE_THRESHOLD, DAILY_RESET, PRIOR, SCALES
from scripts.evaluate_latent_regime import CLOCKS, PANELS, receipt, sha, sources, world
from scripts.latent_bed_turnover_benchmark import check_conservation
from scripts.latent_regime import Models
from scripts.latent_regime_data import DRAWS, START, STEPS, WARM, WORLDS, draw, read, request
from scripts.latent_resource_training_data import plans
from scripts.summarize_regime import read_sites


def audit(data: Path, folder: Path, models: Models) -> dict[str, int]:
    protocol = json.loads((folder / "protocol.json").read_bytes())
    if protocol["sources"] != sources() or protocol["bundle"] != models.key:
        raise ValueError("Source or model mismatch")
    prior = np.asarray(PRIOR)
    reset = np.tile(prior, (len(prior), 1))
    daily = (1 - DAILY_RESET) * np.eye(len(prior)) + DAILY_RESET * reset
    keep = (1 - DAILY_RESET) ** (16 / 24)
    overnight = keep * np.eye(len(prior)) + (1 - keep) * reset
    paths = checked = decisions = 0
    for site, days in read_sites(folder).items():
        inputs = json.loads((folder / f"{site}.json").read_bytes())["inputs"]
        first = request(site, 0).origin
        seen: set[str] = set()
        scores = {}
        for i in range(WARM + STEPS):
            file = data / f"{site}-{i}.npz"
            if inputs[file.name] != sha(file):
                raise ValueError("Input changed")
            req = request(site, i)
            ids = {s.id for s in req.stays}
            if (
                req.origin.at != START + timedelta(days=i)
                or req.origin.wards != first.wards
                or req.origin.edges != first.edges
                or not ids.isdisjoint(seen)
            ):
                raise ValueError("Chronology, site layout or stay identity changed")
            seen.update(ids)
            (a, x), (b, y) = [read(data, site, i, w) for w in WORLDS]
            np.testing.assert_array_equal(a[:, :, 0], b[:, :, 0])
            np.testing.assert_array_equal(x[:, :, 0], y[:, :, 0])
            np.testing.assert_array_equal(x[..., 3], y[..., 3])
            for block in (a, b, x, y):
                for j in range(block.shape[1]):
                    check_conservation(req, block[:, j].swapaxes(0, 1))
                    np.testing.assert_array_equal(block[:, j, ..., 3], block[:, 0, ..., 3])
                paths += block.shape[0] * block.shape[1]
            if i >= WARM:
                k = i % DRAWS
                np.testing.assert_array_equal(np.stack((x[k], y[k])), draw(req, site, i, k + 1))
                checked += 2 * len(plans(req))
            end = req.origin.at + timedelta(hours=8)
            for mechanism, observed in zip(WORLDS, (a, b), strict=True):
                evidence = models.evidence(
                    req, observed[0, 0], executed="no_op", released=end, recorded=end
                )
                scores[i - WARM, mechanism] = np.asarray([evidence.graph, evidence.linear])
        for clock in CLOCKS:
            for panel in PANELS:
                received: set[int] = set()
                for i, day in enumerate(days):
                    now = START + timedelta(days=WARM + i)
                    p = np.stack((prior, prior))
                    available = set()
                    # Walk every calendar day, including days without reports.
                    for j in range(-WARM, i):
                        p = p @ daily
                        if receipt(site, j, clock)[1] <= now:
                            available.add(j)
                            v = scores[j, world(panel, j)]
                            p *= np.exp(v - v.max(axis=1, keepdims=True))
                            p /= p.sum(axis=1, keepdims=True)
                    p = p @ overnight
                    d = day["decisions"][clock][panel]
                    if sorted(available - received) != sorted(d["received_days"]):
                        raise ValueError("Receipt log mismatch")
                    received = available
                    for arm, row in zip(("adaptive", "linear"), p, strict=True):
                        state = d["estimates"][arm]
                        np.testing.assert_allclose(row, state["posterior"], atol=1e-12, rtol=0)
                        scale = 0.0
                        active = row[1:]
                        if active.sum() >= ACTIVE_THRESHOLD:
                            scale = SCALES[
                                1 + int(np.searchsorted(active.cumsum(), active.sum() / 2))
                            ]
                        if (
                            scale != d["arms"][arm]["scale"]
                            or len(received) != state["observations"]
                        ):
                            raise ValueError("Adaptation does not match available history")
                    decisions += 1
    return {
        "paths": paths,
        "scalar_checks": checked,
        "graph_posteriors": decisions,
        "linear_posteriors": decisions,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "models", "results"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(audit(args.data, args.results, Models.open(args.models)), sort_keys=True))
