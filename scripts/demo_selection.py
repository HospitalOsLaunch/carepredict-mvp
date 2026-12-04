"""Export a fixed replay example and verify it against the sealed decision."""

from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from scripts.adaptive_replay import HORIZONS, issue, read
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import replay
from scripts.selection_data import TEST, TICKS, WARM, observed, origin, probe
from scripts.selection_snapshots import delivered, sha


def export(models: Models, results: Path, output: Path) -> None:
    site, tick = TEST[0], TICKS[1]
    decision = probe(site, tick, observed(site, 0)[:tick])
    selector = results / "selector.json"
    issued = read(results / "issued.json")
    if issued["selector_sha256"] != sha(dump(read(selector))):
        raise ValueError("Selector changed")
    (row,) = [r for r in issued["rows"] if (r["site"], r["tick"]) == (site, tick)]
    output.mkdir(parents=True, exist_ok=True)
    (output / "decision.json").write_text(decision.model_dump_json())
    with TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "site.db"
        cold = issue(models, selector, ledger, decision)
        if cold["calibrated"]["reasons"] != ["cold_start"] or cold["weights"] != [1, 0, 0]:
            raise ValueError("Expected physical fallback")
        (output / "cold-H8.json").write_bytes(dump(cold))
        for i, day in enumerate(range(-WARM, 1)):
            req = origin(site, day)
            obs = delivered(site, day, decision.origin.at)
            if obs is None:
                raise ValueError("Missing observation in fixed example")
            (output / f"shift-{i}.json").write_text(req.model_dump_json())
            (output / f"observed-{i}.json").write_text(obs.model_dump_json())
            replay(models, ledger, req, obs)
            if replay(models, ledger, req, obs)["added"]:
                raise ValueError("Duplicate delivery affected history")
        for h in HORIZONS:
            actual = issue(models, selector, ledger, decision, h)
            expected = row["horizons"][h]["arms"]["adaptive"]
            if (
                dump(actual["snapshot"]) != dump(row["snapshot"])
                or actual["selector_sha256"] != issued["selector_sha256"]
                or any(dump(actual[k]) != dump(expected[k]) for k in ("weights", "calibrated"))
                or any(
                    dump(actual["forecast"][k]) != dump(v) for k, v in expected["forecast"].items()
                )
            ):
                raise ValueError("Replay differs from sealed forecast")
            (output / f"expected-{h}.json").write_bytes(dump(actual))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "results", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    export(Models.open(args.models), args.results, args.output)
