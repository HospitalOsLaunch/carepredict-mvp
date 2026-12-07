"""MAIN-H4-20: isolated CPU ablation of sequential interventional pretraining.

The production GraphWorld architecture and H4 paired objective are unchanged.
The extra loss crosses a decision boundary: a predicted census is re-encoded in
the next observation history before the next action is evaluated. Observed
arrivals/staffing at that *second* decision remain available observations; this
is not an open-loop prediction of those observations from the first decision.
No graph or dependent readout used by the product is overwritten by this tool.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor

from hospitalos.latent_world.contract import path_tensors
from hospitalos.latent_world.learning import BOUNDS, Pack, encode_blob, load_net, model_payload
from hospitalos.latent_world.model import GraphWorld
from scripts.latent_pretraining import Pairs, dump, objective, predict, source_hashes
from scripts.sequential_data import Mode, SequentialTransition, generate_corpus

VERSION = "MAIN-H4-20/v1"
ARMS = ("B_natural_origins", "C_interventional", "D_interventional_sequence")
CHANNELS = ("waiting_patients", "occupied_beds", "nursing_minutes")


@dataclass(frozen=True)
class Protocol:
    train_sites: tuple[int, ...] = (30000, 30001, 30002, 30003)
    select_sites: tuple[int, ...] = (30100, 30101)
    evaluate_sites: tuple[int, ...] = (30300, 30301, 30302, 30303)
    episodes_per_site: int = 1
    decisions: int = 4
    updates: int = 20
    batch_size: int = 8
    contrast: float = 1.0
    sequence_weight: float = 0.5
    learning_rate: float = 0.001
    seed: int = 9019
    max_seconds: float = 120.0
    threads: int = 1

    def __post_init__(self) -> None:
        groups = (self.train_sites, self.select_sites, self.evaluate_sites)
        ids = sum(groups, ())
        if (
            not all(groups)
            or len(ids) != len(set(ids))
            or any(type(i) is not int or not 30000 <= i < 40000 for i in ids)
        ):
            raise ValueError("Require distinct new synthetic development sites in [30000, 40000)")
        for name, lo, hi in (
            ("episodes_per_site", 1, 32),
            ("decisions", 2, 16),
            ("updates", 1, 620),
            ("batch_size", 1, 128),
            ("threads", 1, 8),
        ):
            value = getattr(self, name)
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(f"Invalid CPU development budget: {name}")
        for name, lower, upper in (
            ("contrast", 0, 10),
            ("sequence_weight", 0, 10),
            ("learning_rate", 0.000001, 0.1),
            ("max_seconds", 0.01, 3600),
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError(f"Invalid finite protocol value: {name}")
        if type(self.seed) is not int or not 0 <= self.seed < 2**31:
            raise ValueError("Invalid development seed")


@dataclass(frozen=True)
class PreparedCorpus:
    pairs: Pairs
    rows: tuple[SequentialTransition, ...]
    first: Tensor
    second: Tensor
    follow_factual: Tensor


@dataclass(frozen=True)
class FitResult:
    models: dict[str, GraphWorld]
    completed_updates: int
    selected_steps: dict[str, int]
    selection_scores: dict[str, float]
    seconds_by_arm: dict[str, float]
    stopped_for_budget: bool


class BudgetExceeded(RuntimeError):
    """The cooperative CPU budget expired before a complete comparison was possible."""


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise BudgetExceeded("Sequential pretraining CPU wall-time budget exhausted")


def _census(origin: Any) -> np.ndarray:
    frame = origin.history[-1]
    return np.asarray(
        [
            [r.waiting, r.occupied, r.nursing_backlog_minutes]
            for ward in origin.wards
            for r in [frame.wards[ward.id]]
        ],
        dtype=np.float64,
    )


def prepare_corpus(rows: tuple[SequentialTransition, ...]) -> PreparedCorpus:
    """Prepare tensors only from public origins/actions, with explicit causal links.

    Evaluator provenance and future realized exposures are never model inputs.
    A paired origin can follow its control; an interventional origin follows its
    factual branch. Partial execution needs its own branch and is rejected here.
    """
    if not rows:
        raise ValueError("An empty corpus cannot train a model")
    xs: list[Pack] = []
    factual, control, capacities = [], [], []
    indices: dict[tuple[str, int], int] = {}
    for i, row in enumerate(rows):
        key = (row.episode_id, row.tick)
        if key in indices:
            raise ValueError("Duplicate transition within a causal episode")
        indices[key] = i
        if row.origin.at != row.origin.observed_at:
            raise ValueError("Sequential re-encoding requires a current observed census")
        x, boundaries = path_tensors(
            row.origin, row.action, tuple(float(t) for t in range(30, 241, 30))
        )
        if boundaries != BOUNDS or x[3].shape[1] != 16:
            raise ValueError("Sequential corpus must preserve the main H4 integration grid")
        beds = torch.tensor([[w.beds for w in row.origin.wards]], dtype=torch.float32)
        units = beds[:, None, :, None] * beds.new_tensor([1, 1, 30])
        for target in (row.factual, row.control):
            if (
                target.shape != (8, len(row.origin.wards), 3)
                or not np.isfinite(target).all()
                or (target < -1e-8).any()
                or (target[..., 1] > beds.numpy()[0] + 1e-6).any()
            ):
                raise ValueError("Invalid physical H4 targets")
        xs.append(x)
        factual.append(torch.tensor(row.factual[None], dtype=torch.float32) / units)
        control.append(torch.tensor(row.control[None], dtype=torch.float32) / units)
        capacities.append(beds)
    if any(v.shape[1:] != xs[0][j].shape[1:] for x in xs for j, v in enumerate(x)):
        raise ValueError("A training batch requires the same graph size and integration grid")
    first, second, followed = [], [], []
    for i, row in enumerate(rows):
        j = indices.get((row.episode_id, row.tick + 1))
        if j is None:
            continue
        next_row = rows[j]
        if (
            row.site != next_row.site
            or row.split != next_row.split
            or row.next_origin != next_row.origin
            or (next_row.origin.at - row.origin.at).total_seconds() != 1800
            or next_row.origin.history[:-1] != row.origin.history[1:]
        ):
            raise ValueError("Broken causal prefix or cross-site sequential link")
        if row.executed_action == row.action:
            use_factual = True
        elif not row.executed_action:
            use_factual = False
        else:
            raise ValueError("Executed exposure has no matching factual/control branch")
        expected = row.factual[0] if use_factual else row.control[0]
        if not np.allclose(_census(row.next_origin), expected, atol=1e-5, rtol=1e-6):
            raise ValueError("Next observation does not follow the executed branch")
        first.append(i)
        second.append(j)
        followed.append(use_factual)
    if not first:
        raise ValueError("A sequential corpus needs at least one adjacent decision pair")
    pairs = Pairs(
        tuple(torch.cat(v) for v in zip(*xs, strict=True)),
        torch.cat(factual),
        torch.cat(control),
        torch.cat(capacities),
    )
    return PreparedCorpus(
        pairs,
        rows,
        torch.tensor(first, dtype=torch.long),
        torch.tensor(second, dtype=torch.long),
        torch.tensor(followed, dtype=torch.bool),
    )


def _subset(pairs: Pairs, ix: Tensor) -> Pairs:
    return Pairs(
        tuple(v[ix] for v in pairs.x), pairs.factual[ix], pairs.control[ix], pairs.beds[ix]
    )


def reencoded_predictions(
    net: GraphWorld,
    factual: Tensor,
    control: Tensor,
    next_x: Pack,
    follow_factual: Tensor,
) -> tuple[Tensor, Tensor]:
    """Propagate a predicted state through the *next* GRU encoding and action.

    The other history frames precede that next decision. Its two last-frame
    covariates are observations available then. The replacement is differentiable
    and preserves all inherited commitments in next_x; no future target enters it.
    """
    state = torch.where(follow_factual[:, None, None], factual[:, 0], control[:, 0])
    last = torch.cat((state, next_x[0][:, -1, :, 3:]), dim=-1)
    history = torch.cat((next_x[0][:, :-1], last[:, None]), dim=1)
    return predict(net, (history, *next_x[1:]))


def batch_objective(
    net: GraphWorld,
    corpus: PreparedCorpus,
    links: Tensor,
    *,
    contrast: float,
    sequence_weight: float,
) -> tuple[Tensor, Tensor, Tensor]:
    first = _subset(corpus.pairs, corpus.first[links])
    second = _subset(corpus.pairs, corpus.second[links])
    a, b = predict(net, first.x)
    c, d = predict(net, second.x)
    level = (
        objective(a, b, first.factual, first.control, contrast)
        + objective(c, d, second.factual, second.control, contrast)
    ) / 2
    rolled = reencoded_predictions(net, a, b, second.x, corpus.follow_factual[links])
    sequence = objective(*rolled, second.factual, second.control, contrast)
    # All arms run the same forward/backward graph. For B/C this extra term has
    # zero gradient; D changes only its coefficient, not examples or updates.
    return level + sequence_weight * sequence, level, sequence


def _validate_partitions(train: PreparedCorpus, selection: PreparedCorpus) -> None:
    if {r.site for r in train.rows} & {r.site for r in selection.rows}:
        raise ValueError("Selection sites overlap training")
    if {r.parent_id for r in train.rows} & {r.parent_id for r in selection.rows}:
        raise ValueError("Selection episodes overlap training")
    if {r.split for r in train.rows} - {"train", "development"}:
        raise ValueError("Training cannot consume a held-out partition")
    if {r.split for r in selection.rows} != {"select"}:
        raise ValueError("Use a separate, explicit model-selection partition")


@torch.no_grad()
def _selection_score(net: GraphWorld, corpus: PreparedCorpus) -> float:
    # This common criterion does not contain the new sequence weight.
    return float(
        objective(*predict(net, corpus.pairs.x), corpus.pairs.factual, corpus.pairs.control, 1.0)
    )


def fit_arms(
    protocol: Protocol,
    natural: PreparedCorpus,
    interventional: PreparedCorpus,
    selection: PreparedCorpus,
    initial: GraphWorld,
    *,
    deadline: float | None = None,
) -> FitResult:
    """Round-robin matched updates; a time cap cannot favor one trained arm."""
    for corpus in (natural, interventional):
        _validate_partitions(corpus, selection)
    if len(natural.first) != len(interventional.first) or len(natural.rows) != len(
        interventional.rows
    ):
        raise ValueError("Natural and interventional arms require equal transition budgets")
    expected_shape = {k: v.shape for k, v in GraphWorld().state_dict().items()}
    if (
        {k: v.shape for k, v in initial.state_dict().items()} != expected_shape
        or not initial.messages
        or not initial.actions
    ):
        raise ValueError("The ablation preserves the production GraphWorld architecture")
    models = {name: load_net(initial.state_dict()).train() for name in ARMS}
    opts = {
        name: torch.optim.Adam(net.parameters(), lr=protocol.learning_rate)
        for name, net in models.items()
    }
    best = {name: _selection_score(net, selection) for name, net in models.items()}
    states = {
        name: {k: v.detach().clone() for k, v in net.state_dict().items()}
        for name, net in models.items()
    }
    steps = dict.fromkeys(ARMS, 0)
    elapsed = dict.fromkeys(ARMS, 0.0)
    rng = torch.Generator().manual_seed(protocol.seed + 1)
    completed = 0
    stopped = False
    for step in range(1, protocol.updates + 1):
        if deadline is not None and time.monotonic() >= deadline:
            stopped = True
            break
        links = torch.randint(len(natural.first), (protocol.batch_size,), generator=rng)
        for name in ARMS:
            start = time.monotonic()
            data = natural if name == ARMS[0] else interventional
            weight = protocol.sequence_weight if name == ARMS[2] else 0.0
            opt, net = opts[name], models[name]
            opt.zero_grad()
            loss, _, _ = batch_objective(
                net, data, links, contrast=protocol.contrast, sequence_weight=weight
            )
            if not torch.isfinite(loss):
                raise ValueError("Non-finite training loss")
            torch.autograd.backward(loss)
            torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0, error_if_nonfinite=True)
            opt.step()
            elapsed[name] += time.monotonic() - start
        completed = step
        if step % 20 == 0 or step == protocol.updates:
            for name, net in models.items():
                score = _selection_score(net, selection)
                if score < best[name]:
                    best[name], steps[name] = score, step
                    states[name] = {k: v.detach().clone() for k, v in net.state_dict().items()}
    if not completed:
        raise BudgetExceeded("No complete matched optimizer round within the CPU budget")
    if completed % 20 and completed != protocol.updates:
        for name, net in models.items():
            score = _selection_score(net, selection)
            if score < best[name]:
                best[name], steps[name] = score, completed
                states[name] = {k: v.detach().clone() for k, v in net.state_dict().items()}
    return FitResult(
        {name: load_net(state) for name, state in states.items()},
        completed,
        steps,
        best,
        elapsed,
        stopped,
    )


def _summary(
    error: Tensor, contrast: Tensor, rows: tuple[SequentialTransition, ...]
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for label, chosen in (
        ("all", list(range(len(rows)))),
        ("prior_0", [i for i, row in enumerate(rows) if row.prior_actions == 0]),
        ("prior_1", [i for i, row in enumerate(rows) if row.prior_actions == 1]),
        ("prior_2_plus", [i for i, row in enumerate(rows) if row.prior_actions >= 2]),
    ):
        if not chosen:
            result[label] = {"transitions": 0, "sites": 0, "mae": None, "contrast_mae": None}
            continue
        per_site = {}
        for site in sorted({rows[i].site for i in chosen}):
            ix = [i for i in chosen if rows[i].site == site]
            per_site[str(site)] = {
                "mae": error[ix].abs().mean((0, 1, 2)).tolist(),
                "contrast_mae": contrast[ix].abs().mean((0, 1, 2)).tolist(),
            }
        result[label] = {
            "transitions": len(chosen),
            "episode_parents": len({rows[i].parent_id for i in chosen}),
            "sites": len(per_site),
            "mae": np.mean([r["mae"] for r in per_site.values()], axis=0).tolist(),
            "contrast_mae": np.mean(
                [r["contrast_mae"] for r in per_site.values()], axis=0
            ).tolist(),
            "per_site": per_site,
        }
    return result


@torch.no_grad()
def evaluate(net: GraphWorld | None, corpus: PreparedCorpus) -> dict[str, Any]:
    """Score the same panel for every arm, including unselected candidate actions."""
    data = corpus.pairs
    if net is None:
        a = b = data.x[0][:, -1:, :, :3].expand_as(data.factual)
    else:
        a, b = predict(net, data.x)
    units = data.beds[:, None, :, None] * a.new_tensor([1, 1, 30])
    error, contrast = (a - data.factual) * units, ((a - b) - (data.factual - data.control)) * units
    out = {
        "channels": CHANNELS,
        "common_panel": _summary(error, contrast, corpus.rows),
        "brier": None,
        "brier_reason": (
            "GraphWorld emits conditional state means, not calibrated risk probabilities"
        ),
    }
    if net is not None:
        second = _subset(data, corpus.second)
        rolled = reencoded_predictions(
            net, a[corpus.first], b[corpus.first], second.x, corpus.follow_factual
        )
        scale = second.beds[:, None, :, None] * a.new_tensor([1, 1, 30])
        err = (rolled[0] - second.factual) * scale
        delta = ((rolled[0] - rolled[1]) - (second.factual - second.control)) * scale
        out["two_decision_rollout"] = _summary(
            err, delta, tuple(corpus.rows[int(i)] for i in corpus.second)
        )
    return out


def corpus_digest(rows: tuple[SequentialTransition, ...]) -> str:
    """Hash inputs, targets and ancestry without feeding evaluator metadata to the model."""
    digest = hashlib.sha256()
    for row in rows:
        record = {
            "site": row.site,
            "split": row.split,
            "episode_id": row.episode_id,
            "parent_id": row.parent_id,
            "tick": row.tick,
            "prior_actions": row.prior_actions,
            "mode": row.mode,
            "mechanism_family": row.mechanism_family,
            "pressure": row.pressure,
            "seed": row.seed,
            "origin": row.origin.model_dump(mode="json"),
            "next_origin": row.next_origin.model_dump(mode="json"),
            "action": [a.model_dump(mode="json") for a in row.action],
            "executed_action": [a.model_dump(mode="json") for a in row.executed_action],
        }
        digest.update(dump(record))
        for values in (row.factual, row.control):
            digest.update(np.asarray(values, dtype="<f8").tobytes())
    return digest.hexdigest()


def _sources() -> dict[str, str]:
    result = source_hashes()
    root = Path(__file__).resolve().parents[1]
    for path in (root / "scripts").glob("*sequential*.py"):
        result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    path = root / "scripts/interventional_coverage.py"
    if path.exists():
        result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(result.items()))


def load_initial_checkpoint(path: Path) -> GraphWorld:
    """Read only an explicitly supplied development artifact, with safe torch decoding."""
    return load_net(model_payload(path.read_bytes())["weights"])


def _generate(
    protocol: Protocol, sites: tuple[int, ...], split: str, mode: Mode, deadline: float
) -> tuple[SequentialTransition, ...]:
    rows: list[SequentialTransition] = []
    for site in sites:
        _check_deadline(deadline)
        rows.extend(
            generate_corpus(
                (site,),
                episodes_per_site=protocol.episodes_per_site,
                decisions=protocol.decisions,
                split=split,
                mode=mode,
                seed=protocol.seed,
                nodes=4,
            )
        )
    return tuple(rows)


def build(
    output: Path, protocol: Protocol, initial_checkpoint: Path | None = None
) -> dict[str, Any]:
    """Build an isolated graph-only research bundle; never install or promote it."""
    if output.exists():
        raise FileExistsError(output)
    started = time.monotonic()
    deadline = started + protocol.max_seconds
    previous_threads = torch.get_num_threads()
    torch.set_num_threads(protocol.threads)
    try:
        with torch.random.fork_rng(devices=[]):
            torch.manual_seed(protocol.seed)
            initial = (
                load_initial_checkpoint(initial_checkpoint) if initial_checkpoint else GraphWorld()
            )
            initial_blob = encode_blob({"weights": initial.state_dict()})
            raw = {
                "natural_train": _generate(
                    protocol, protocol.train_sites, "train", "paired", deadline
                ),
                "interventional_train": _generate(
                    protocol, protocol.train_sites, "train", "interventional", deadline
                ),
                "selection": _generate(
                    protocol, protocol.select_sites, "select", "interventional", deadline
                ),
                "evaluation": _generate(
                    protocol, protocol.evaluate_sites, "test", "interventional", deadline
                ),
            }
            prepared = {name: prepare_corpus(rows) for name, rows in raw.items()}
            fit = fit_arms(
                protocol,
                prepared["natural_train"],
                prepared["interventional_train"],
                prepared["selection"],
                initial,
                deadline=deadline,
            )
            panel = prepared["evaluation"]
            results = {
                "A_initial": evaluate(initial, panel),
                "persistence_no_latent": evaluate(None, panel),
                **{name: evaluate(net, panel) for name, net in fit.models.items()},
            }
            blobs = {
                f"{name}.pt": encode_blob({"weights": net.state_dict(), "scope": VERSION})
                for name, net in fit.models.items()
            }
            blobs["results.json"] = dump(results)
            hashes = _sources()
            git = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            manifest = {
                "protocol": VERSION,
                "scope": "synthetic_development_graph_only",
                "promotion_authorized": False,
                "dependent_readouts_refitted": False,
                "scientific_qualification": "not_established",
                "settings": asdict(protocol),
                "protocol_sha256": hashlib.sha256(dump(asdict(protocol))).hexdigest(),
                "base_commit": git.stdout.strip() if git.returncode == 0 else None,
                "source_sha256": hashes,
                "code_sha256": hashlib.sha256(dump(hashes)).hexdigest(),
                "initial_graph_sha256": hashlib.sha256(initial_blob).hexdigest(),
                "initial_checkpoint_sha256": hashlib.sha256(
                    initial_checkpoint.read_bytes()
                ).hexdigest()
                if initial_checkpoint
                else None,
                "initialization": "explicit_development_checkpoint"
                if initial_checkpoint
                else "random_same_seed",
                "data_sha256": {name: corpus_digest(rows) for name, rows in raw.items()},
                "data_counts": {
                    name: {
                        "transitions": len(rows),
                        "sites": len({r.site for r in rows}),
                        "episode_parents": len({r.parent_id for r in rows}),
                    }
                    for name, rows in raw.items()
                },
                "completed_updates_per_arm": fit.completed_updates,
                "paired_transitions_per_arm": 2 * protocol.batch_size * fit.completed_updates,
                "batch_order_seed": protocol.seed + 1,
                "selected_steps": fit.selected_steps,
                "selection_scores": fit.selection_scores,
                "selection_rule": (
                    "common H4 factual/control/contrast objective on disjoint select sites"
                ),
                "compute_matching": "Matched transitions, updates, batch indices and compute graph",
                "seconds_by_arm": fit.seconds_by_arm,
                "stopped_for_budget": fit.stopped_for_budget,
                "wall_seconds": time.monotonic() - started,
                "wall_budget_scope": (
                    "cooperative checks between generator sites and matched three-arm rounds; "
                    "final scoring completes"
                ),
                "torch": str(torch.__version__),
                "numpy": np.__version__,
                "limitations": [
                    "Synthetic development only; the final qualification cohort is unused",
                    "Natural-origin arm has local counterfactuals; its environment follows control",
                    "Sequential loss assimilates second-decision observed arrivals and staffing",
                    "No claim of calibrated risk, hospital validity or production qualification",
                    "Graph-only artifacts need refitted readouts before hybrid pipeline evaluation",
                ],
                "sha256": {name: hashlib.sha256(blob).hexdigest() for name, blob in blobs.items()},
            }
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="sequential-build-", dir=output.parent) as temp:
                staging = Path(temp) / "bundle"
                staging.mkdir()
                for name, blob in blobs.items():
                    (staging / name).write_bytes(blob)
                (staging / "manifest.json").write_bytes(dump(manifest))
                if output.exists():
                    raise FileExistsError(output)
                staging.rename(output)
            return manifest
    finally:
        torch.set_num_threads(previous_threads)


def load_graph(folder: Path, arm: str) -> GraphWorld:
    """Verify a research bundle before loading one graph; this does not promote it."""
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if (
        manifest.get("protocol") != VERSION
        or manifest.get("scope") != "synthetic_development_graph_only"
        or arm not in ARMS
        or manifest.get("promotion_authorized") is not False
    ):
        raise ValueError("Unexpected sequential research artifact contract")
    name = f"{arm}.pt"
    blob = (folder / name).read_bytes()
    if hashlib.sha256(blob).hexdigest() != manifest["sha256"][name]:
        raise ValueError("Graph bytes do not match the sequential manifest")
    return load_net(model_payload(blob)["weights"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--initial-checkpoint", type=Path)
    parser.add_argument("--train-sites", default="30000,30001,30002,30003")
    parser.add_argument("--select-sites", default="30100,30101")
    parser.add_argument("--evaluate-sites", default="30300,30301,30302,30303")
    parser.add_argument("--episodes-per-site", type=int, default=1)
    parser.add_argument("--decisions", type=int, default=4)
    parser.add_argument("--updates", type=int, default=20)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--seed", type=int, default=9019)
    parser.add_argument("--sequence-weight", type=float, default=0.5)
    parser.add_argument("--max-seconds", type=float, default=120)
    args = parser.parse_args()
    settings = {k: v for k, v in vars(args).items() if k not in {"output", "initial_checkpoint"}}
    for key in ("train_sites", "select_sites", "evaluate_sites"):
        settings[key] = tuple(int(i.strip()) for i in settings[key].split(","))
    manifest = build(args.output, Protocol(**settings), args.initial_checkpoint)
    print(
        json.dumps(
            {
                "output": str(args.output),
                "completed_updates_per_arm": manifest["completed_updates_per_arm"],
                "promotion_authorized": False,
                "stopped_for_budget": manifest["stopped_for_budget"],
            }
        )
    )


if __name__ == "__main__":
    main()
