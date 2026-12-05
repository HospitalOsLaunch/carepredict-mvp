"""Write a self-contained synthetic CLI example and verify it against the scored comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch

from scripts.evaluate_intrashift import receipt
from scripts.intrashift_data import HALF, WARM, observed, origin, probe
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import Interval, Observation, replay
from scripts.summarize_intrashift import forecast


def example(models: Models, results: Path, out: Path) -> None:
    # Post-hoc illustration of a changed ranking. No observations beyond the
    # query timestamp are exported, including reports still in transit.
    site, panel, tick = 12102, "on_off", 12
    source = json.loads((results / f"{site}.json").read_bytes())["panels"][panel]
    target = next(r for r in source["probes"] if r["tick"] == tick)
    decision = probe(site, tick, observed(site, 0, panel)[:tick])
    out.mkdir(parents=True, exist_ok=False)
    (out / "decision.json").write_text(decision.model_dump_json(), encoding="utf8")
    with TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "example.sqlite"
        for day in range(-WARM, 1):
            req = origin(site, day)
            intervals = []
            for j, row in enumerate(observed(site, day, panel)):
                r, t = receipt(req.origin.at, site, j, "prompt" if day < 0 else "delayed")
                if t <= decision.origin.at:
                    intervals.append(Interval(index=j, released=r, recorded=t, row=row.tolist()))
            obs = Observation(
                executed="no_op", intervals=sorted(intervals, key=lambda v: v.recorded)
            )
            (out / f"shift-{day + WARM}.json").write_text(req.model_dump_json(), encoding="utf8")
            (out / f"observed-{day + WARM}.json").write_text(obs.model_dump_json(), encoding="utf8")
            for interval in obs.intervals:
                # Reopen the journal on every receipt to exercise persistence.
                one = Observation(executed=obs.executed, intervals=[interval])
                replay(models, ledger, req, one)
                if replay(models, ledger, req, one)["added"]:
                    raise ValueError("A duplicate delivery changed the journal")
        # Also demonstrate a fresh H8 ranking on every half-hour. Use a separate
        # journal so that predictions see only events ingested by that instant.
        live = Path(tmp) / "continuous.sqlite"
        for day in range(-WARM, 0):
            warm = Observation.model_validate_json(
                (out / f"observed-{day + WARM}.json").read_bytes()
            )
            replay(models, live, origin(site, day), warm)
        ongoing = origin(site, 0)
        path = observed(site, 0, panel)
        timeline = []
        for step in range(1, 17):
            now = ongoing.origin.at + step * HALF
            arrivals = []
            for j in range(step):
                published, received = receipt(ongoing.origin.at, site, j, "delayed")
                if received == now:
                    arrivals.append(
                        Interval(
                            index=j, released=published, recorded=received, row=path[j].tolist()
                        )
                    )
            if arrivals:
                replay(models, live, ongoing, Observation(executed="no_op", intervals=arrivals))
            current = replay(models, live, probe(site, step, path[:step]))
            if dump(current["adaptation"]) != dump(
                source["streams"]["delayed"][step]["states"]["interval"]
            ):
                raise ValueError("Continuous replay and benchmark disagree on receipt history")
            scored = next((r for r in source["probes"] if r["tick"] == step), None)
            if scored is not None:
                comparison = forecast(scored, "delayed", "H8", "interval_mix")
                if comparison["choice"] != current["choice"]:
                    raise ValueError("Continuous replay and benchmark rankings differ")
                np.testing.assert_allclose(
                    comparison["predicted_by_unit"],
                    current["predicted_by_unit"],
                    atol=1e-10,
                    rtol=0,
                )
            keys = (
                "at",
                "weights",
                "plans",
                "choice",
                "flagged",
                "mean_change_by_unit",
                "total_change_p10",
                "total_change_p90",
                "probability_worse",
                "pareto",
                "selected_plan",
            )
            timeline.append(
                {
                    "arrived": [v.index for v in arrivals],
                    "scored": scored is not None,
                    **{k: current[k] for k in keys},
                }
            )
        (out / "continuous.json").write_bytes(
            dump(
                {
                    "scope": "synthetic_development",
                    "site": site,
                    "panel": panel,
                    "clock": "delayed",
                    "horizon": "H8",
                    "status": "comparison_only",
                    "decisions": timeline,
                }
            )
        )
        for mix in (True, False):
            mode = "mix" if mix else "point"
            result = replay(models, ledger, decision, mix=mix)
            expected = forecast(target, "delayed", "H8", "interval_" + mode)
            for key in ("choice", "restricted_choice", "pareto", "flagged", "plans"):
                if expected[key] != result[key]:
                    raise ValueError("CLI and benchmark rank different plans")
            for key in (
                "predicted_by_unit",
                "probability_worse",
                "probability_best",
                "total_p10",
                "total_p90",
            ):
                np.testing.assert_allclose(result[key], expected[key], rtol=0, atol=1e-10)
            expected_state = source["streams"]["delayed"][tick]["states"]["interval"]
            if dump(result["adaptation"]) != dump(expected_state):
                raise ValueError("CLI and benchmark use different evidence")
            (out / f"expected-{mode}.json").write_bytes(dump(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "results", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    example(Models.open(args.models), args.results, args.output)
