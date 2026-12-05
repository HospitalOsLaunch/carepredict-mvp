"""Independent forward filtering, stock checks and post-hoc matched-twin diagnostics."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.admission_residual import LIMIT
from hospitalos.latent_world.regime import DAILY_RESET, PRIOR, SCALES
from hospitalos.latent_world.scenarios import Array, initial_state
from scripts.evaluate_intrashift import CLOCKS, HORIZONS, inputs, receipt, sha, sources
from scripts.intrashift_data import (
    DAY,
    DRAWS,
    HALF,
    PANELS,
    SWITCH,
    WARM,
    active,
    controls,
    observed,
    origin,
    probe,
)
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.latent_regime_data import draw
from scripts.latent_residual_fit import batch
from scripts.summarize_intrashift import first_pair, forecast, paired, read_sites

Row = dict[str, Any]


@torch.no_grad()
def scores(site: int, panel: str, models: Models) -> dict[tuple[int, int], Array]:
    """Rebuild graph and linear evidence without the journal or stored likelihoods."""
    b = models.bundle
    result = {}
    for d in range(-WARM, 1):
        req = origin(site, d)
        x = observed(site, d, panel)
        z = batch(req, x[None, None], b.base, b.weights, factual_plan="no_op")
        rows = []
        for name in ("graph-510", "linear"):
            net = b.nets[name]
            hidden = net.start(z.initial)
            series = []
            for j in range(req.steps):
                hidden, delta = net.step(z.x[:, j], z.graph, hidden)
                losses = []
                for scale in SCALES:
                    logit = z.offset[:, j] + torch.clamp(scale * delta, -LIMIT, LIMIT)
                    loss = (
                        z.trials[:, j] * torch.nn.functional.softplus(logit)
                        - z.admitted[:, j] * logit
                    )
                    losses.append(float(loss.double().sum()))
                series.append(losses[0] - np.asarray(losses))
            rows.append(series)
        for j in range(req.steps):
            result[d, j] = np.stack([r[j] for r in rows])
    return result


def verify_states(site: int, panel: str, record: Row, models: Models) -> tuple[int, float]:
    ratios = scores(site, panel, models)
    p = np.asarray(PRIOR)
    reset = np.tile(p, (len(p), 1))

    def transition(n: int) -> Array:
        keep = (1 - DAILY_RESET) ** (n / 48)
        return np.asarray(keep * np.eye(len(p)) + (1 - keep) * reset)

    count = 0
    largest = 0.0
    for clock in CLOCKS:
        for t, state in enumerate(record["streams"][clock]):
            now = DAY + t * HALF
            n = 0
            while n < 16 and receipt(DAY, site, n, clock)[1] <= now:
                n += 1
            if n != state["used"]:
                raise ValueError("Incorrect received prefix")
            posterior = np.stack([p, p])
            previous = None
            for d in range(-WARM, 1):
                for j in range(n if not d else 16):
                    k = 48 * d + j + 1
                    if previous is not None:
                        posterior = posterior @ transition(k - previous)
                    posterior *= np.exp(ratios[d, j])
                    posterior /= posterior.sum(axis=1, keepdims=True)
                    previous = k
            if previous is None:
                raise ValueError("Missing initial history")
            posterior = posterior @ transition(t - previous)
            for name, row in zip(("interval", "linear"), posterior, strict=True):
                expected = state["states"][name]["posterior"]
                np.testing.assert_allclose(row, expected, atol=1e-12, rtol=0)
                largest = max(largest, float(np.max(np.abs(row - expected))))
                count += 1
    return count, largest


def twin(site: int, panels: Row, panel: str, clock: str) -> Row:
    """First divergence is knowable only to the evaluator with the matched twin."""
    other = "always_off" if panel == "off_on" else "always_on"
    a, b = (observed(site, 0, p) for p in (panel, other))
    changed = np.flatnonzero(np.any(a != b, axis=(1, 2)))
    first = int(changed[0]) + 1 if len(changed) else None
    rows = panels[panel]["streams"][clock]
    stable = panels[other]["streams"][clock]
    seen = next((r["tick"] for r in rows if first is not None and r["used"] >= first), None)
    for i, (u, v) in enumerate(zip(rows, stable, strict=True)):
        if (seen is None or i < seen) and u["weights"] != v["weights"]:
            raise ValueError("Matched states diverged before a differing interval was available")
    confirmation = first_pair(rows[SWITCH + 1 :], "interval", panel == "off_on")
    return {
        "site": site,
        "first_different_minutes": None if first is None else 30 * (first - SWITCH),
        "first_used_different_minutes": None if seen is None else 30 * (seen - SWITCH),
        "confirmed_before_difference": confirmation is not None
        and (seen is None or confirmation < seen),
        "confirmed_within_four_after_difference_seen": confirmation is not None
        and confirmation <= SWITCH + 8
        and seen is not None
        and confirmation >= seen,
        "could_confirm_twice_by_four": seen is not None and seen <= SWITCH + 7,
    }


def audit(data: Path, folder: Path, models: Models) -> Row:
    spec = json.loads((folder / "protocol.json").read_bytes())
    if spec["sources"] != sources() or spec["bundle"] != models.key:
        raise ValueError("Source or model mismatch")
    sites = read_sites(folder)
    vectors = probes = paths = checked = balances = 0
    largest = 0.0
    for site, panels in sites.items():
        if inputs(data, site) != json.loads((folder / f"{site}.json").read_bytes())["inputs"]:
            raise ValueError("Changed control data")
        for panel, record in panels.items():
            n, err = verify_states(site, panel, record, models)
            vectors += n
            largest = max(largest, err)
            x = observed(site, 0, panel)
            start = initial_state(origin(site, 0))
            past = np.concatenate((start[None], x[:-1, :, :3]))
            admitted = past[..., 0] + x[..., 3] - x[..., 0]
            exits = past[..., 1] + admitted - x[..., 1]
            np.testing.assert_array_equal(admitted, x[..., 4])
            np.testing.assert_array_equal(exits, x[..., 5])
            balances += admitted.size
            for item in record["probes"]:
                t = item["tick"]
                req = probe(site, t, x[:t])
                np.testing.assert_array_equal(initial_state(req), x[t - 1, :, :3])
                y = controls(data, site, panel, t, req)
                if (
                    sha(req.model_dump_json().encode()) != item["request_sha256"]
                    or sha(np.asarray(y, dtype="<f8").tobytes()) != item["controls_sha256"]
                ):
                    raise ValueError("Changed forecast request or control")
                j = (site + t) % DRAWS
                scalar = draw(req, site, 32 + t, j + 1)[int(active(panel, t))]
                np.testing.assert_array_equal(y[j], scalar)
                probes += 1
                paths += y.shape[0] * y.shape[1]
                checked += len(scalar)
    latency: Row = {}
    for h in HORIZONS:
        latency[h] = {}
        for arm in ("interval_point", "interval_mix", "batch_mix", "shift_point"):
            values = []
            for panels in sites.values():
                diffs = [
                    forecast(r, "delayed", h, arm)["metrics"]["regret"]
                    - forecast(r, "prompt", h, arm)["metrics"]["regret"]
                    for p in PANELS[:2]
                    for r in panels[p]["probes"]
                ]
                values.append(float(np.mean(diffs)))
            latency[h][arm] = paired(values)
    return {
        "probes": probes,
        "control_paths": paths,
        "matched_scalar_paths": checked,
        "stock_balances": balances,
        "posterior_vectors": vectors,
        "max_absolute_difference": largest,
        "post_hoc_delayed_minus_prompt_regret": latency,
        "post_hoc_twins": {
            c: {p: [twin(s, panels, p, c) for s, panels in sites.items()] for p in PANELS[:2]}
            for c in CLOCKS
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "data", "results", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    payload = dump(audit(args.data, args.results, Models.open(args.models)))
    with args.output.open("xb") as f:
        f.write(payload)
