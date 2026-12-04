"""MAIN-H4-10. Learn admission errors of a fixed simulator on disjoint sites."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import torch
from torch import Tensor

from hospitalos.latent_world.admission_residual import (
    LIMIT,
    VERSION,
    Kind,
    Residual,
    SiteCorrection,
    context,
    fingerprint,
    inputs,
)
from hospitalos.latent_world.learning import decode_blob, load_net
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    available_staff,
    check_coefficients,
    explore,
    initial_state,
    transfer_features,
)
from scripts.latent_pretraining import dump, source_hashes
from scripts.latent_residual_data import DEV, HISTORY, SELECT, TRAIN, WORLDS, entries, records
from scripts.latent_resource_graph_fit import restore, save
from scripts.latent_resource_training_data import Plan, plans

SEEDS = (510, 511, 512)
UPDATES = 360
PENALTY = 2.0
KINDS: dict[str, Kind] = {
    "linear": "linear",
    "local": "local",
    **{f"graph-{s}": "graph" for s in SEEDS},
}


class Batch(NamedTuple):
    x: Tensor
    initial: Tensor
    graph: Tensor
    offset: Tensor
    trials: Tensor
    admitted: Tensor


def concat(rows: list[Batch]) -> Batch:
    return Batch(*(torch.cat([r[i] for r in rows]) for i in range(len(Batch._fields))))


def executed_plan(req: ScenarioRequest, name: str, *, history: bool = False) -> Plan:
    """Resolve one executed proposal at its original appointment."""
    menu = plans(req)[:1] if history else plans(req)
    matched = [p for p in menu if p.name == name]
    if len(matched) != 1:
        raise ValueError("Unknown or ambiguous executed plan")
    for candidate in req.plans:
        if candidate.id == name:
            moves = candidate.moves_at(req.origin.at)
            if moves is None or candidate.departure_offer_ids:
                raise ValueError("Expired or unsupported executed plan")
            return replace(matched[0], moves=moves, cleaning=candidate.cleaning_at(req.origin.at))
    return matched[0]


def initial_dirty(req: ScenarioRequest) -> Array:
    jobs = req.bed_turnover.jobs if req.bed_turnover else ()
    return np.asarray([sum(j.unit_id == w.id for j in jobs) for w in req.origin.wards], dtype=float)


def check_dirty(previous: Array, exits: Array, blocked: Array) -> None:
    # This contract has no independent closures. Each exit can add at most
    # one cleaning job. Completed jobs may reduce the count in the same cell.
    if np.any(blocked > previous + exits):
        raise ValueError("Dirty bed stock exceeds prior jobs and exits")


def batch(
    req: ScenarioRequest,
    paths: Array,
    base: GraphWorld,
    weights: dict[str, Any],
    *,
    history: bool = False,
    factual_plan: str | None = None,
    prefix: bool = False,
) -> Batch:
    """Teacher forcing. Shift stocks back before reconstructing admission opportunities."""
    if prefix and (factual_plan is None or paths.ndim != 5 or not 0 < paths.shape[2] <= req.steps):
        raise ValueError("A prefix requires a nonempty observation of one executed plan")
    steps = paths.shape[2] if prefix else req.steps
    if factual_plan is not None:
        menu = [executed_plan(req, factual_plan, history=history)]
    else:
        menu = plans(req)[:1] if history else plans(req)
    n = len(req.origin.wards)
    if (
        paths.ndim != 5
        or paths.shape[1:] != (len(menu), steps, n, 8)
        or not np.isfinite(paths).all()
        or np.any(paths < 0)
        or req.origin.lag_minutes
        or req.origin.at < datetime.fromisoformat(weights["available_from"])
    ):
        raise ValueError("Invalid or premature admission observations")
    beds = np.array([w.beds for w in req.origin.wards], dtype=float)
    staff = np.stack([available_staff(req, p.moves)[:steps] for p in menu])
    start = np.broadcast_to(initial_state(req), (*paths.shape[:2], 1, n, 3))
    prev = np.concatenate((start, paths[:, :, :-1, :, :3]), axis=2)
    arrivals, admitted, exits, blocked = (paths[..., i] for i in range(3, 7))
    check_dirty(initial_dirty(req), exits[..., 0, :], blocked[..., 0, :])
    check_dirty(blocked[..., :-1, :], exits[..., 1:, :], blocked[..., 1:, :])
    queue = prev[..., 0] + arrivals
    occupied = prev[..., 1] - exits
    work = prev[..., 2]
    trials = np.minimum(queue, beds - occupied - blocked)
    counts = paths[..., [0, 1, 3, 4, 5, 6, 7]]
    if (
        np.any(counts != np.floor(counts))
        or np.any(occupied < 0)
        or np.any(admitted > trials)
        or not np.array_equal(queue - admitted, paths[..., 0])
        or not np.array_equal(occupied + admitted, paths[..., 1])
        or not np.array_equal(beds - occupied - admitted - blocked, paths[..., 7])
    ):
        raise ValueError("Inconsistent admission opportunities or patient stocks")
    x = inputs(beds, staff, queue, occupied, work, arrivals, exits, blocked)
    coef = weights["turnover_readouts"]["no_latent"]["admit"]
    offset = transfer_features(staff, work, beds, np.zeros_like(work))[..., :3] @ np.asarray(coef)
    initial, graph = context(req, base)
    size = len(paths) * len(menu)

    def pack(a: Array) -> Tensor:
        return torch.as_tensor(a, dtype=torch.float32).flatten(0, 1)

    return Batch(
        pack(x),
        initial.expand(size, -1, -1),
        graph.expand(size, -1, -1),
        pack(offset),
        pack(trials),
        pack(admitted),
    )


def examples(data: Path, sites: range, base: GraphWorld, weights: dict[str, Any]) -> Batch:
    if sites not in (TRAIN, SELECT):
        raise ValueError("Use only the disjoint fitting or selection partition")
    # Both mechanisms enter the same population. No world, site, plan or
    # future label is fed to the network.
    return concat(
        [
            batch(req, paths, base, weights)
            for site in sites
            for world in WORLDS
            for req, paths in records(data, site, world)
        ]
    )


def nll(b: Batch, delta: Tensor) -> Tensor:
    # Binomial likelihood, ignoring the constant combinatorial factor.
    logit = b.offset + delta
    return b.trials * torch.nn.functional.softplus(logit) - b.admitted * logit


def prediction(net: Residual, b: Batch) -> Tensor:
    pred: Tensor = net(b.x, b.initial, b.graph)
    return pred


def loss(net: Residual, b: Batch) -> Tensor:
    return nll(b, prediction(net, b)).sum() / b.trials.sum().clamp_min(1)


def train(
    kind: Kind, seed: int, training: Batch, selection: Batch, steps: int = UPDATES
) -> tuple[Residual, int, float]:
    torch.manual_seed(seed)
    net = Residual(kind)
    optimizer = torch.optim.AdamW(net.parameters(), lr=0.006)
    rng = torch.Generator().manual_seed(seed + 1)
    best = float("inf")
    chosen = 0
    state = {}
    for step in range(1, steps + 1):
        ix = torch.randint(len(training.x), (96,), generator=rng)
        mini = Batch(*(x[ix] for x in training))
        optimizer.zero_grad()
        torch.autograd.backward(loss(net, mini))
        torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0, error_if_nonfinite=True)
        optimizer.step()
        if step % 30 == 0 or step == steps:
            with torch.no_grad():
                score = float(loss(net, selection))
            if score < best:
                best = score
                chosen = step
                state = {k: v.detach().clone() for k, v in net.state_dict().items()}
    net.load_state_dict(state)
    return net.eval(), chosen, best


@dataclass
class Bundle:
    base: GraphWorld
    weights: dict[str, Any]
    nets: dict[str, Residual]
    available_at: datetime


@dataclass
class Policy:
    base: GraphWorld
    weights: dict[str, Any]
    correction: SiteCorrection | None = None

    @property
    def scale(self) -> float:
        return self.correction.scale if self.correction else 0.0

    def replay(self, req: ScenarioRequest) -> dict[str, Any]:
        scenario = ScenarioRequest.model_validate({**req.model_dump(), "flow_readout": "no_latent"})
        if not scenario.shared_resources:
            raise ValueError("Only shared comparison replays are supported")
        result = explore(scenario, self.base, 0, self.weights, correction=self.correction)
        if result["selected_plan"] != "no_op" or result["review_plan_id"] is not None:
            raise ValueError("Unexpected recommendation")
        return result


def select_scale(b: Batch, delta: Tensor, *, intercept: bool = False) -> float:
    # Prefer exact zero on ties or weak evidence. Six prior factual paths
    # yield a single site-wide scalar. No per-plan or future adaptation.
    options = [0.0] + (
        [i / 10 for i in range(-20, 21) if i] if intercept else [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]
    )
    scores = [
        float(nll(b, (v * delta).clamp(-LIMIT, LIMIT)).sum()) + (PENALTY if v else 0.0)
        for v in options
    ]
    return options[int(np.argmin(scores))]


@torch.no_grad()
def adapt(bundle: Bundle, history: list[tuple[ScenarioRequest, Array]]) -> dict[str, Policy]:
    if len(history) != HISTORY:
        raise ValueError("Require six prior factual shifts")
    hospital = history[0][0].origin.hospital_id
    if any(req.origin.hospital_id != hospital for req, _ in history):
        raise ValueError("Require non-overlapping factual shifts at one site")
    end = bundle.available_at
    rows = []
    for req, paths in sorted(history, key=lambda pair: pair[0].origin.at):
        if req.origin.at < end or paths.shape[:2] != (1, 1):
            raise ValueError(
                "Require distinct non-overlapping factual shifts at one site after fitting"
            )
        rows.append(batch(req, paths, bundle.base, bundle.weights, history=True))
        # Synthetic observations become available at the end of the shift.
        end = req.origin.at + timedelta(hours=req.horizon_hours)
    b = concat(rows)
    key = fingerprint(bundle.weights)

    def policy(name: str, net: Residual | None, scale: float) -> Policy:
        c = SiteCorrection(bundle.base, key, hospital, end, name, net, scale)
        return Policy(bundle.base, bundle.weights, c)

    result = {
        "physical": Policy(bundle.base, bundle.weights),
        "intercept": policy(
            "intercept", None, select_scale(b, torch.ones_like(b.offset), intercept=True)
        ),
        "unscaled": policy("unscaled", bundle.nets["graph-510"], 1.0),
    }
    for name, net in bundle.nets.items():
        result[name] = policy(name, net, select_scale(b, prediction(net, b)))
    return result


@torch.no_grad()
def conditional_scores(
    policies: dict[str, Policy], req: ScenarioRequest, paths: Array
) -> dict[str, dict[str, float]]:
    """One-step scores on observed histories, separate from open-loop rollout metrics."""
    ref = policies["physical"]
    b = batch(req, paths, ref.base, ref.weights)
    n = b.trials.sum()
    if n <= 0:
        raise ValueError("No admission opportunities to score")
    result = {}
    for name, p in policies.items():
        c = p.correction
        if c:
            c.validate(req.model_copy(update={"flow_readout": "no_latent"}), ref.base, ref.weights)
        raw = prediction(c.net, b) if c and c.net is not None else torch.ones_like(b.offset)
        delta = (p.scale * raw).clamp(-LIMIT, LIMIT)
        prob = (b.offset + delta).sigmoid()
        brier = b.admitted * (1 - prob).square() + (b.trials - b.admitted) * prob.square()
        result[name] = {
            "log_loss": float(nll(b, delta).sum() / n),
            "brier": float(brier.sum() / n),
            "absolute_correction": float(((prob - b.offset.sigmoid()).abs() * b.trials).sum() / n),
        }
    return result


def fit(data: Path, parent: Path, output: Path) -> None:
    manifest = json.loads((parent / "manifest.json").read_bytes())
    prior = set(manifest["training_sites"] + manifest["selection_sites"])
    if (
        prior & {*TRAIN, *SELECT, *DEV}
        or manifest["training_sites"] != list(range(9100, 9124))
        or manifest["selection_sites"] != list(range(9200, 9206))
    ):
        raise ValueError("Require the independent MAIN-H4-09 physical fit")
    base, weights, _ = restore(parent, "refit")
    base.requires_grad_(False)
    training = examples(data, TRAIN, base, weights)
    selection = examples(data, SELECT, base, weights)
    output.mkdir(parents=True, exist_ok=False)
    states = {}
    selected = {}
    for name, kind in KINDS.items():
        seed = int(name.split("-")[1]) if kind == "graph" else SEEDS[0]
        net, step, score = train(kind, seed, training, selection)
        states[name] = net.state_dict()
        selected[name] = {"step": step, "selection_log_loss": score}
        print(name, step, score, flush=True)
    # Synthetic convention: completed outcomes are immediately available.
    # Selection outcomes also inform the model and must precede local history.
    available = max(
        req.origin.at + timedelta(hours=req.horizon_hours)
        for site in (*TRAIN, *SELECT)
        for _, req, _, _ in entries(data, site, False)
    ).isoformat()
    digest = save(
        output / "residual.pt",
        {
            "base": base.state_dict(),
            "weights": dump(weights).decode(),
            "states": states,
            "available_at": available,
            "method": VERSION,
        },
    )
    report = {
        "method": VERSION,
        "scope": "synthetic_development",
        "G1": "not_frozen",
        "G2": "NO_GO",
        "training_sites": list(TRAIN),
        "selection_sites": list(SELECT),
        "diagnostic_sites": list(DEV),
        "parent_refit_sha256": manifest["sha256"]["refit"],
        "sha256": digest,
        "available_at": available,
        "updates": UPDATES,
        "penalty": PENALTY,
        "primary": "graph-510",
        "selected": selected,
        "training_paths": len(training.x),
        "selection_paths": len(selection.x),
        "torch": str(torch.__version__),
        "numpy": np.__version__,
        "source_sha256": source_hashes(),
    }
    (output / "manifest.json").write_bytes(dump(report))


def load(folder: Path) -> Bundle:
    report = json.loads((folder / "manifest.json").read_bytes())
    blob = (folder / "residual.pt").read_bytes()
    if (
        report["method"] != VERSION
        or report["scope"] != "synthetic_development"
        or hashlib.sha256(blob).hexdigest() != report["sha256"]
    ):
        raise ValueError("Invalid admission residual fingerprint")
    payload = decode_blob(blob)
    if (
        payload["method"] != VERSION
        or set(payload["states"]) != set(KINDS)
        or payload["available_at"] != report["available_at"]
    ):
        raise ValueError("Incompatible residual bundle")
    base = load_net(payload["base"]).requires_grad_(False)
    weights = json.loads(payload["weights"])
    check_coefficients(weights)
    nets = {}
    for name, kind in KINDS.items():
        state = payload["states"][name]
        if not all(torch.isfinite(v).all() for v in state.values()):
            raise ValueError("Nonfinite admission weights")
        net = Residual(kind)
        net.load_state_dict(state)
        nets[name] = net.eval()
    return Bundle(base, weights, nets, datetime.fromisoformat(payload["available_at"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "parent", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    fit(args.data, args.parent, args.output)
