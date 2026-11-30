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
from hospitalos.latent_world.scenarios import Array
from scripts.evaluate_latent_issued_plans import evaluate_arm, issued, outcome
from scripts.evaluate_latent_world import online, stats
from scripts.latent_bed_turnover_data import eight_hours, realized, shifts
from scripts.replay_latent_shifts import TARGETS, score

POLICIES = ("standard", "verified_short_actions")


def observed_frames(
    req: ScenarioRequest, actual: Array, delay: timedelta = timedelta()
) -> list[dict[str, Any]]:
    """Date independent measurements on the physical grid before joining to an archive."""
    frames = []
    for h, slot in enumerate(actual, start=1):
        at = req.origin.at + timedelta(minutes=30 * h)
        frames.append(
            {
                "at": at.isoformat(),
                "available_at": (at + delay).isoformat(),
                "wards": {
                    ward.id: dict(zip(TARGETS, (int(v[0]), int(v[1]), float(v[2])), strict=True))
                    for ward, v in zip(req.origin.wards, slot, strict=True)
                },
            }
        )
    return frames


def booked_case(req: ScenarioRequest, binding: Literal["transport", "smr"]) -> ScenarioRequest:
    at = req.origin.at
    stay = sorted(req.stays, key=lambda s: s.id)[0]
    booking = {
        "stay_id": stay.id,
        "available_at": at,
        "ready_at": at,
        "transport_at": at + timedelta(minutes=435 if binding == "transport" else 330),
        "smr_at": at + timedelta(minutes=435 if binding == "smr" else 330),
        "handoff_median_minutes": 15.0,
        "offers": [
            {
                "id": kind,
                "resource": kind,
                "available_at": at,
                "accept_at": at + timedelta(minutes=255),
                "slot_at": at + timedelta(minutes=300),
            }
            for kind in ("transport", "smr")
        ],
    }
    return ScenarioRequest.model_validate(
        {**eight_hours(req).model_dump(), "plans": [], "departure_bookings": [booking]}
    )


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
            binding: Literal["transport", "smr"] = "transport" if i == 0 else "smr"
            req = booked_case(base, binding)
            archive = issued(req, Path(folder) / "site.sqlite", True)
            reference = next(p for p in archive["plans"] if p["id"] == "no_op")
            for kind in ("transport", "smr"):
                arm = next(
                    p
                    for p in archive["plans"]
                    if [o["id"] for o in p["departure_offers"]] == [kind]
                )
                if not arm["executable_at_issue"] or arm["mean"][:8] != reference["mean"][:8]:
                    raise ValueError(
                        "A late action altered a pre-action forecast or was already elapsed"
                    )
                action = Candidate(id=kind, departure_offer_ids=(kind,))
                changes = []
                for j in range(4):
                    seed = 71_000_000 + site * 128 + i * 8 + j
                    hold = realized(req, None, seed)
                    actual = realized(req, action, seed)
                    if j == 0:
                        frames = observed_frames(req, actual)
                        archived_score = score(
                            [archive],
                            [
                                {
                                    "hospital_id": req.origin.hospital_id,
                                    "origin_at": archive["decision_at"],
                                    "forecast_id": archive["forecast_id"],
                                    "bundle_id": archive["bundle_id"],
                                    "new_action_during_followup": True,
                                    "executed_plan_id": arm["id"],
                                    "frames": frames,
                                }
                            ],
                            strict_live=True,
                        )
                        if (
                            archived_score["scored"] != 1
                            or archived_score["counts"].get("matched_executed_arm") != 1
                        ):
                            raise ValueError("H8 scoring failed on the delivered arm")
                    if not np.array_equal(hold[:8], actual[:8]):
                        raise ValueError("A future action altered the independent H4 observations")
                    delta = hold[7:, :, 0] - actual[7:, :, 0]
                    changes.append((15 * (delta[:-1] + delta[1:])).sum(axis=0))
                gain = np.mean(changes, axis=0)
                rows.append(
                    {
                        "site": site,
                        "shift": i,
                        "binding": binding,
                        "action": kind,
                        "id": archive["forecast_id"],
                        "arm": arm["id"],
                        "scored_half_hours": len(archive["target_times"]),
                        "forecast_gain": arm["gain_vs_no_op"],
                        "gain": float(gain.sum()),
                        "harmed": bool(np.any(gain < 0)),
                        "zero": bool(np.all(gain == 0)),
                    }
                )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("guard", "h8", "learning"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.experiment == "learning":
        torch.set_num_threads(1)
        checkpoint = (
            Path(__file__).resolve().parents[1] / "src/hospitalos/latent_world/synthetic_initial.pt"
        )
        report_learning = {}
        for name, sites, alternate in (
            ("historical", range(500, 508), False),
            ("alternating", range(3550, 3558), True),
        ):
            with TemporaryDirectory() as directory:
                report_learning[name] = online(
                    checkpoint, Path(directory), sites=sites, alternating=alternate
                )
        args.output.write_text(json.dumps(report_learning, indent=2, allow_nan=False) + "\n")
        return
    guard = args.experiment == "guard"
    start = 3120 if guard else 3300
    sites = range(start, start + 16)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        batches = list(pool.map(guard_site if guard else h8_site, sites))
    rows = [r for batch in batches for r in batch]
    report: dict[str, Any] = {"sites": len(sites), "independent_draws_per_shift": 4, "rows": rows}
    if guard:
        for policy in POLICIES:
            subset = [r for r in rows if r["policy"] == policy]
            report[policy] = {
                k: sum(r[k] for r in subset)
                for k in (
                    "automatic_action",
                    "arbitrations",
                    "late_selections",
                    "unit_limit_violations",
                    "realized_increase_in_any_unit",
                )
            }
            report[policy]["neutral_active"] = sum(
                r["automatic_action"] and r["gain_vs_hold"] == 0 for r in subset
            )
            report[policy]["gain_vs_hold"] = stats(
                [np.mean([r["gain_vs_hold"] for r in subset if r["site"] == s]) for s in sites]
            )

        def policy_means(site: int, key: str) -> float:
            return float(
                np.subtract(
                    *[
                        np.mean(
                            [r[key] for r in rows if r["policy"] == policy and r["site"] == site]
                        )
                        for policy in reversed(POLICIES)
                    ]
                )
            )

        rng = np.random.default_rng(712)
        draws = rng.integers(0, len(sites), (3000, len(sites)))
        harm_rates = []
        for policy in POLICIES:
            counts = np.array(
                [
                    [
                        sum(r[k] for r in rows if r["policy"] == policy and r["site"] == s)
                        for k in ("realized_increase_in_any_unit", "automatic_action")
                    ]
                    for s in sites
                ]
            )
            samples = counts[draws].sum(1)
            harm_rates.append(
                np.divide(
                    samples[:, 0],
                    samples[:, 1],
                    out=np.full(len(samples), np.nan),
                    where=samples[:, 1] > 0,
                )
            )
        report["paired_harm_rate_ci95"] = np.nanquantile(
            harm_rates[1] - harm_rates[0], [0.025, 0.975]
        ).tolist()
        report["paired_gain"] = stats([policy_means(s, "gain_vs_hold") for s in sites])
        report["paired_active_rate"] = stats([policy_means(s, "automatic_action") for s in sites])
    else:
        for kind in ("transport", "smr"):
            for state in ("binding", "other_binds"):
                subset = [
                    r
                    for r in rows
                    if r["action"] == kind and (r["binding"] == kind) == (state == "binding")
                ]
                report[kind + "_" + state] = {
                    "shifts": len(subset),
                    "gain_H4_H8": stats([r["gain"] for r in subset]),
                    "zero_effect": sum(r["zero"] for r in subset),
                    "unit_harmed": sum(r["harmed"] for r in subset),
                }
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
