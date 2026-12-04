"""Export a dated replay for one preselected site in two separate synthetic worlds."""

from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from scripts import shift14_data as data
from scripts.adaptive_replay import read
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import replay
from scripts.selection_snapshots import sha
from scripts.shift14_cache import predictions, request
from scripts.shift14_decision import issue, present


def export(models: Models, cache: Path, results: Path, output: Path) -> None:
    site = data.TEST[0]
    cal = results / "calibration.json"
    issued = read(results / "issued.json")
    fingerprint = sha(dump(read(cal)))
    if issued["calibration_sha256"] != fingerprint:
        raise ValueError("Different calibration")
    for condition in ("stable", "both"):
        folder = output / condition
        folder.mkdir(parents=True, exist_ok=True)
        previous = None
        with TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "history.db"
            for t in data.TICKS:
                req = request(site, t, condition)
                (folder / f"decision-{t}.json").write_text(req.model_dump_json())
                if previous is None:
                    cold = issue(models, ledger, req, cal)
                    if "cold_start" not in cold["monitor"]["reasons"] or any(
                        b["probabilities"] is not None or b["review"] != "no_op"
                        for b in cold["horizons"].values()
                    ):
                        raise ValueError("Cold history must suspend reviews and probabilities")
                    (folder / "cold.json").write_bytes(dump(cold))
                for i, d in enumerate(range(-data.WARM, 1)):
                    obs = data.delivered(site, d, req.origin.at, condition, previous)
                    if obs is None:
                        continue
                    origin = data.origin(site, d)
                    (folder / f"shift-{i}.json").write_text(origin.model_dump_json())
                    (folder / f"received-{t}-{i}.json").write_text(obs.model_dump_json())
                    replay(models, ledger, origin, obs)
                    if replay(models, ledger, origin, obs)["added"]:
                        raise ValueError("Redelivery changed the evidence")
                previous = req.origin.at
                (row,) = [
                    r
                    for r in issued["rows"]
                    if (r["site"], r["condition"], r["tick"]) == (site, condition, t)
                ]
                expected = present(row, predictions(cache, req, models))
                expected.update(
                    calibration_sha256=fingerprint,
                    request_sha256=row["snapshot"]["request_sha256"],
                    evidence_sha256=row["snapshot"]["evidence_sha256"],
                )
                actual = issue(models, ledger, req, cal)
                if dump(actual) != dump(expected):
                    raise ValueError("Restarted replay differs from sealed comparison")
                (folder / f"expected-{t}.json").write_bytes(dump(actual))
            # Reopening a past decision after later receipts must reproduce the original.
            earlier = request(site, data.TICKS[0], condition)
            if (
                dump(issue(models, ledger, earlier, cal))
                != (folder / f"expected-{data.TICKS[0]}.json").read_bytes()
            ):
                raise ValueError("Later receipts leaked into the first decision")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "cache", "results", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    export(Models.open(args.models), args.cache, args.results, args.output)
