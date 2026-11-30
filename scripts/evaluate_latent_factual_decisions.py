"""Paired synthetic validation of delivered decisions and late H8 departure offers."""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import numpy as np
import torch

from hospitalos.latent_world.scenario_contract import Candidate, ScenarioRequest
from scripts.evaluate_latent_issued_plans import evaluate_arm, issued, outcome
from scripts.evaluate_latent_world import stats
from scripts.latent_bed_turnover_data import eight_hours, realized, shifts

POLICIES = ("standard", "verified_short_actions")


def booked_case(req: ScenarioRequest, binding: Literal["transport", "smr"]) -> ScenarioRequest:
    at = req.origin.at
    stay = sorted(req.stays, key=lambda s: s.id)[0]
    booking = {
        "stay_id": stay.id, "available_at": at, "ready_at": at,
        "transport_at": at + timedelta(minutes=435 if binding == "transport" else 330),
        "smr_at": at + timedelta(minutes=435 if binding == "smr" else 330),
        "handoff_median_minutes": 15.0,
        "offers": [{"id": kind, "resource": kind, "available_at": at,
                    "accept_at": at + timedelta(minutes=255), "slot_at": at + timedelta(minutes=300)}
                   for kind in ("transport", "smr")],
    }
    return ScenarioRequest.model_validate({**eight_hours(req).model_dump(), "plans": [],
                                           "departure_bookings": [booking]})


def guard_site(site: int) -> list[dict[str, Any]]:
    torch.set_num_threads(1)
    rows = []
    with TemporaryDirectory() as folder:
        db = Path(folder) / "site.sqlite"
        for i, base in enumerate(shifts(site)):
            seed = 70_000_000 + site * 128 + i * 8
            hold = outcome(base, None, seed)
            for policy in POLICIES:
                req = base.model_copy(update={"planning_policy": policy})
                archive = issued(req, db, True)
                result = evaluate_arm(req, archive, hold, seed)
                rows.append(dict(site=site, shift=i, policy=policy, **result))
    return rows


def h8_site(site: int) -> list[dict[str, Any]]:
    torch.set_num_threads(1)
    rows = []
    with TemporaryDirectory() as folder:
        for i, base in enumerate(shifts(site)):
            if i == 2:
                break
            binding: Literal["transport","smr"] = "transport" if i == 0 else "smr"
            req = booked_case(base, binding)
            archive = issued(req, Path(folder)/"site.sqlite", True)
            reference = next(p for p in archive["plans"] if p["id"] == "no_op")
            for kind in ("transport", "smr"):
                arm = next(p for p in archive["plans"] if [o["id"] for o in p["departure_offers"]] == [kind])
                if not arm["executable_at_issue"] or arm["mean"][:8] != reference["mean"][:8]:
                    raise ValueError("A late action altered a pre-action forecast or was already elapsed")
                action = Candidate(id=kind, departure_offer_ids=(kind,))
                changes = []
                for j in range(4):
                    seed = 71_000_000 + site*128 + i*8 + j
                    hold = realized(req, None, seed)
                    actual = realized(req, action, seed)
                    if not np.array_equal(hold[:8], actual[:8]):
                        raise ValueError("A future action altered the independent H4 observations")
                    delta = hold[7:,:,0] - actual[7:,:,0]
                    changes.append((15*(delta[:-1]+delta[1:])).sum(axis=0))
                gain = np.mean(changes, axis=0)
                rows.append(dict(site=site, shift=i, binding=binding, action=kind,
                                 id=archive["forecast_id"], arm=arm["id"],
                                 forecast_gain=arm["gain_vs_no_op"], gain=float(gain.sum()),
                                 harmed=bool(np.any(gain < 0)), zero=bool(np.all(gain == 0))))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment",choices=("guard","h8"))
    parser.add_argument("output",type=Path)
    parser.add_argument("--workers",type=int,default=4)
    args = parser.parse_args()
    guard = args.experiment == "guard"
    start = 3100 if guard else 3300
    sites = range(start,start+16)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        batches = list(pool.map(guard_site if guard else h8_site,sites))
    rows = [r for batch in batches for r in batch]
    report: dict[str, Any] = {"sites": len(sites), "independent_draws_per_shift":4,"rows":rows}
    if guard:
        for policy in POLICIES:
            subset = [r for r in rows if r["policy"]==policy]
            report[policy] = {
                k: sum(r[k] for r in subset) for k in ("automatic_action","arbitrations","late_selections",
                "unit_limit_violations","realized_increase_in_any_unit")}
            report[policy]["gain_vs_hold"] = stats([
                np.mean([r["gain_vs_hold"] for r in subset if r["site"]==s]) for s in sites])
        def policy_means(site: int, key: str) -> float:
            return float(np.subtract(*[np.mean([r[key] for r in rows if r["policy"]==policy and r["site"]==site])
                                       for policy in reversed(POLICIES)]))
        report["paired_gain"] = stats([policy_means(s,"gain_vs_hold") for s in sites])
        report["paired_active_rate"] = stats([policy_means(s,"automatic_action") for s in sites])
    else:
        for kind in ("transport","smr"):
            for state in ("binding","other_binds"):
                subset = [r for r in rows if r["action"]==kind and (r["binding"]==kind)==(state=="binding")]
                report[kind+"_"+state] = {"shifts":len(subset), "gain_H4_H8":stats([r["gain"] for r in subset]),
                    "zero_effect":sum(r["zero"] for r in subset),"unit_harmed":sum(r["harmed"] for r in subset)}
    args.output.write_text(json.dumps(report,indent=2,allow_nan=False)+"\n")


if __name__ == "__main__":
    main()
