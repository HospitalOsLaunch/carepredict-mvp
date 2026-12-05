"""Chronological calibration rollouts, then evaluation on later disjoint sites."""

from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path

import numpy as np

from hospitalos.latent_world.scenarios import Array
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.shift15_bank import MODEL_SHA256
from scripts.shift15_experiment import digest, save
from scripts.shift15_policy import costs
from scripts.shift16_cal import fit
from scripts.shift16_menu import label
from scripts.shift16_policy import BASE, POLICIES, REGIMES, Policy, Row, decision, outlook
from scripts.shift16_world import CAL, TEST, request, truth

PROTOCOL = Path(__file__).resolve().parents[1] / "docs/decision_support/SHIFT16_PROTOCOL.md"


def bundle(folder: Path) -> Models:
    models = Models.open(folder)
    if models.key != MODEL_SHA256:
        raise ValueError("Wrong frozen model")
    return models


def outcome(delta: Array) -> Row:
    bad = bool(delta.max() > 60)
    return {"won": bool(delta.sum() < 0 and not bad), "harmed": bad, "delta": delta.tolist()}


class World:
    """Evaluator-only paired branches. No future or regime passed into the policy."""

    def __init__(self, site: int, draw: int, policy: Policy):
        self.site = site
        self.draw = draw
        self.policy = policy
        self.req = request(site)
        self.paths: dict[Plan, Array] = {}
        self.fill(policy.menu.options(BASE, 0, True))

    def fill(self, plans: list[Plan]) -> None:
        missing = list(dict.fromkeys(p for p in plans if p not in self.paths))
        if missing:
            paths = truth(self.req, self.site, missing, self.draw)
            for j, p in enumerate(missing):
                self.paths[p] = paths[:, j]

    def ensure(self, current: Plan, t: int, candidate: Plan) -> None:
        if candidate not in self.paths:
            self.fill([p for k in range(t, 16) for p in self.policy.menu.options(current, k, True)])
        if not np.array_equal(self.paths[current][:, :t], self.paths[candidate][:, :t]):
            raise ValueError("Candidate changed the observed past")


class Episode:
    def __init__(self, world: World, regime: int, end: int, arm: str):
        self.w = world
        self.g = regime
        self.end = end
        self.arm = arm
        self.meta = {
            "site": world.site,
            "draw": world.draw,
            "regime": REGIMES[regime],
            "end": end,
            "policy": arm,
        }
        self.current = BASE
        self.prior = 0
        self.trace: list[Row] = []
        self.before: list[Plan] = []
        self.alerts: set[str] = set()

    def effect(self, p: Plan, base: Plan) -> Row:
        return outcome(
            costs(self.w.paths[p][self.g], self.end) - costs(self.w.paths[base][self.g], self.end)
        )

    def propose(self) -> tuple[Plan | None, Row, Row]:
        t = len(self.trace)
        observed = self.w.paths[self.current][self.g, :t].copy()
        p, raw = self.w.policy.nominate(self.arm, self.end, self.current, observed, self.prior)
        # Only the calibration fitter or retrospective scorer may inspect this target.
        if p is None:
            return None, raw, {"won": None, "harmed": None, "delta": None}
        self.w.ensure(self.current, t, p)
        return p, raw, self.effect(p, self.current)

    def advance(self, proposal: tuple[Plan | None, Row, Row], model: Row | None) -> None:
        p, raw, target = proposal
        if (model is None) != (self.arm != "calibrated"):
            raise ValueError("Missing or unexpected calibration")
        chosen, step = decision(raw, self.current, p, model)
        step["locked"] = chosen == self.current and not any(
            len(self.w.policy.menu.options(chosen, k, self.arm in ("wide", "calibrated"))) > 1
            for k in range(len(self.trace) + 1, self.end)
        )
        self.before.append(self.current)
        self.alerts.update(step["alerts"])
        self.prior += int(chosen != self.current)
        self.current = chosen
        self.trace.append({**step, **target, "cumulative_alerts": sorted(self.alerts)})

    def terminal(self, t: int) -> Row:
        step = self.trace[t]
        selected = step["reason"] == "selected"
        return {
            **self.meta,
            "tick": t,
            "prior": step["prior"],
            "success": step["success"] if selected else 0.0,
            "loss": step["loss"] if selected else 0.0,
            **self.effect(self.current, self.before[t]),
        }

    def finish(self, maps: Row | None) -> Row:
        if len(self.trace) != self.end:
            raise ValueError("Incomplete episode")
        if self.arm == "calibrated":
            if maps is None:
                raise ValueError("Missing policy calibration")
            for t, step in enumerate(self.trace):
                step["outlook"] = {**self.terminal(t), **outlook(step, maps[str(t)]["outlook"])}
        return {
            **self.meta,
            "actions": self.prior,
            "final": label(self.current),
            "trace": self.trace,
            **self.effect(self.current, BASE),
        }


def train(models: Models, dest: Path) -> None:
    worlds: list[World] = []
    for site in CAL:
        policy = Policy(request(site), models)
        worlds.extend(World(site, d, policy) for d in range(4))
    maps: Row = {}
    rows: list[Row] = []
    for end in (8, 16):
        episodes = [Episode(w, g, end, "calibrated") for w in worlds for g in range(3)]
        group: Row = {}
        for t in range(end):
            batch = [e.propose() for e in episodes]
            data = [
                {**e.meta, **raw, **target}
                for e, (p, raw, target) in zip(episodes, batch, strict=True)
                if p is not None
            ]
            model = fit(data, end, t)
            group[str(t)] = {"gate": model}
            for e, proposal in zip(episodes, batch, strict=True):
                e.advance(proposal, model)
            print(
                "Calibration",
                end,
                t,
                len(data),
                sum(e.trace[t]["reason"] == "selected" for e in episodes),
                flush=True,
            )
        for t in range(end):
            group[str(t)]["outlook"] = fit([e.terminal(t) for e in episodes], end, t)
        rows.extend(e.finish(group) for e in episodes)
        maps[str(end)] = group
    save(dest / "calibration_rows.json", rows)
    freeze(dest / "maps.json", maps, digest(dest / "calibration_rows.json"))


def freeze(path: Path, maps: Row, source: str) -> None:
    save(
        path,
        {
            "G2": "NO_GO",
            "model": MODEL_SHA256,
            "protocol": digest(PROTOCOL),
            "calibration_sites": list(CAL),
            "calibration_rows_sha256": source,
            "maps": maps,
        },
    )


def frozen(path: Path) -> Row:
    from scripts.shift16_metrics import refit

    data = json.loads(path.read_bytes())
    source = path.with_name("calibration_rows.json")
    if (
        data["G2"] != "NO_GO"
        or data["model"] != MODEL_SHA256
        or data["protocol"] != digest(PROTOCOL)
        or data["calibration_sites"] != list(CAL)
        or data["calibration_rows_sha256"] != digest(source)
        or data["maps"] != refit(json.loads(source.read_bytes()))
    ):
        raise ValueError("Calibration provenance mismatch")
    return dict(data["maps"])


def evaluate(site: int, draws: int, models: Models, maps: Row) -> list[Row]:
    policy = Policy(request(site), models)
    rows: list[Row] = []
    for d in range(draws):
        world = World(site, d, policy)
        for g in range(3):
            for end in (8, 16):
                group = maps[str(end)]
                for arm in POLICIES:
                    e = Episode(world, g, end, arm)
                    for t in range(end):
                        proposal = e.propose()
                        e.advance(proposal, group[str(t)]["gate"] if arm == "calibrated" else None)
                    rows.append(e.finish(group))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--stage", choices=("train", "test"), required=True)
    args = parser.parse_args()
    models = bundle(args.models)
    dest = args.output
    if args.stage == "train":
        dest.mkdir(parents=True, exist_ok=False)
        train(models, dest)
        return
    from scripts.shift16_metrics import summary

    maps = frozen(dest / "maps.json")
    rows: list[Row] = []
    for site in TEST:
        batch = evaluate(site, 6, models, maps)
        rows.extend(batch)
        gc.collect()
        print("Evaluated", site, flush=True)
    save(dest / "rows.json", rows)
    save(dest / "summary.json", summary(rows))
    save(
        dest / "manifest.json",
        {
            "G2": "NO_GO",
            "scope": "synthetic_development",
            "protocol": digest(PROTOCOL),
            "files": {
                f: digest(dest / f)
                for f in ("rows.json", "summary.json", "maps.json", "calibration_rows.json")
            },
        },
    )


if __name__ == "__main__":
    main()
