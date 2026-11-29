"""Non-mutating probes for the receipt-time review at ef56b5c. Run from the repo root."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
import torch
from fastapi.testclient import TestClient

from hospitalos.latent_world.scenarios import events, first_incident
from scripts.latent_flow_benchmark import make_requests, meter
from scripts.replay_latent_shifts import forecast as frozen_replay
from scripts.replay_latent_shifts import score as score_replay
from services.api.hybrid_app import create_app


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def iso(t: str, minutes: int) -> str:
    return (datetime.fromisoformat(t) + timedelta(minutes=minutes)).isoformat()


def main() -> None:
    torch.set_num_threads(1)
    req = make_requests(181, 1, 87)[0]
    data = req.model_dump(mode="json")
    at = req.origin.at
    clock = at
    probe: dict[str, Any] = {}
    with (
        TemporaryDirectory() as tmp,
        TestClient(
            create_app(clock=lambda: clock, latent_database=Path(tmp) / "review.sqlite")
        ) as client,
    ):

        def post(route: str, body: dict[str, Any]) -> tuple[int, Any]:
            r = client.post("/hybrid/latent/" + route, json=body)
            return r.status_code, r.json()

        fc = {"origin": data["origin"], "action": []}
        code, issued = post("forecast", fc)
        assert code == 200
        code, baseline = post("scenarios", data)
        assert code == 200
        probe["exact_origin"] = 200
        checks = {}
        for lag in (1, 7, 29, 30, 35, 65, 241):
            clock = at + timedelta(minutes=lag)
            late = deepcopy(data)
            late["origin"]["history"][-1]["available_at"] = clock.isoformat()
            old_code, old_res = post("scenarios", late)
            late["origin"]["at"] = clock.isoformat()
            new_code, new_res = post("scenarios", late)
            shifted = deepcopy(data)
            shifted["origin"]["at"] = clock.isoformat()
            for f in shifted["origin"]["history"]:
                f["at"] = iso(f["at"], lag)
                f["available_at"] = iso(f["available_at"], lag)
            phase_code, _ = post("scenarios", shifted)
            stale_code, stale = post("scenarios", data)
            checks[str(lag)] = {
                "origin_at_measure": old_code,
                "origin_at_receipt": new_code,
                "regular_grid_ending_at_receipt": phase_code,
                "stale_snapshot_without_new_report": stale_code,
                "stale_output_equals_original": digest(stale) == digest(baseline),
                "stale_already_ended_bins": min(8, lag // 30),
                "measure_anchor_error": old_res["detail"][0]["msg"],
                "receipt_anchor_error": new_res["detail"][0]["msg"],
            }
            assert (old_code, new_code, phase_code, stale_code) == (422, 422, 200, 200)
        probe["http_by_delay_minutes"] = checks
        # Late correction to an earlier frame can be consumed at a still synchronous origin.
        correction = deepcopy(data)
        frame = correction["origin"]["history"][-2]
        frame["available_at"] = at.isoformat()
        frame["wards"][req.origin.wards[0].id]["arrivals"] += 8
        clock = at
        code, corrected = post("scenarios", correction)
        probe["earlier_frame_corrected_at_valid_origin"] = {
            "code": code,
            "changed_arrival_distribution": not np.allclose(
                corrected["arrival_expectations"], baseline["arrival_expectations"]
            ),
        }
        leaked = deepcopy(correction)
        leaked["origin"]["history"][-2]["available_at"] = iso(at.isoformat(), 1)
        probe["future_receipt_at_initial_issue_http"] = post("scenarios", leaked)[0]
        assert probe["future_receipt_at_initial_issue_http"] == 422

        # Choose the plan changing the first already-ended cell most on this fixed real API call.
        clock = at + timedelta(minutes=35)
        _, stale = post("scenarios", data)
        base = np.array(stale["plans"][0]["mean"])[0]
        differences = [
            (float(np.max(abs(np.array(p["mean"])[0, :, 0] - base[:, 0]))), p)
            for p in stale["plans"][1:]
        ]
        diff, p = max(differences, key=lambda v: v[0])
        probe["retroactive_action"] = {
            "past_slot_end": iso(at.isoformat(), 30),
            "request_clock": clock.isoformat(),
            "plan_id": p["id"],
            "move": p["moves"],
            "max_queue_difference_patients_in_past_bin": diff,
        }
        assert diff > 0
        # Force a fresh late forecast distinct from the cached one to check learning guard.
        late_fc = {"origin": data["origin"], "action": data["plans"][0]["moves"]}
        _, late_issued = post("forecast", late_fc)
        y, _ = meter(req, (), 1_910_000 + 181 * 31)
        ids = [w.id for w in req.origin.wards]
        path = [{uid: row[j, :3].tolist() for j, uid in enumerate(ids)} for row in y]
        clock = at + timedelta(hours=4)
        label = {
            "forecast_id": late_issued["forecast_id"],
            "executed": fc,
            "trajectory": path,
            "available_at": clock.isoformat(),
        }
        late_code, err = post("outcome", label)
        assert late_code == 422
        probe["learning_guard_after_first_target"] = {
            "code": late_code,
            "detail": err["detail"],
        }
        label["forecast_id"] = issued["forecast_id"]
        success, ver = post("outcome", label)
        assert success == 200
        code, replay = post("forecast", fc)
        assert code == 200 and replay == issued
        scode, serr = post("scenarios", data)
        assert scode == 422
        probe["initial_result_after_learning"] = {
            "training": ver,
            "forecast_code": code,
            "forecast_bytes_semantically_identical": replay == issued,
            "scenarios_code": scode,
            "scenarios_detail": serr["detail"],
            "scenario_has_issued_at": "issued_at" in baseline,
            "scenario_has_forecast_id": "forecast_id" in baseline,
        }
        # Only time of availability changes: model input for a valid past frame is unchanged.
        earlier = deepcopy(data)
        earlier["origin"]["hospital_id"] = "independent-review-site"
        rc, old = post("scenarios", earlier)
        earlier["origin"]["history"][-2]["available_at"] = at.isoformat()
        rc2, new = post("scenarios", earlier)
        assert rc == rc2 == 200
        probe["same_values_earlier_frame_different_receipt_equal_output"] = old == new

    times = []
    for site in range(180, 192):
        for j, r in enumerate(make_requests(site, 12, 87)):
            path, _ = meter(r, (), 1_910_000 + 31 * site + j)
            # Cross-check the production first-incident function independently from raw path.
            before = np.array(
                [
                    [
                        getattr(r.origin.history[-1].wards[w.id], k)
                        for k in ("waiting", "occupied", "nursing_backlog_minutes")
                    ]
                    for w in r.origin.wards
                ]
            )
            flags = events(r, np.concatenate((before[None], path[:, :, :3])))
            rise = (flags[1:] & ~flags[:-1]).any(axis=(1, 2))
            h = np.flatnonzero(rise)
            mass, none = first_incident(r, path[:, None])
            assert (not len(h)) == bool(none)
            if len(h):
                assert mass[int(h[0])].sum() > 0.99
                times.append(30 * (1 + int(h[0])))
    probe["synthetic_factual_crossings"] = {
        "n_origins": 144,
        "with_onset": len(times),
        "first_endpoint_histogram": dict(sorted(Counter(times).items())),
        "if_issued_late": {
            str(d): {
                "first_endpoint_already_observed_in_truth": sum(v <= d for v in times),
                "first_interval_straddles_issue": sum(v - 30 < d < v for v in times),
                "first_interval_strictly_after_or_starts_at_issue": sum(v - 30 >= d for v in times),
            }
            for d in (0, 7, 35, 65, 241)
        },
    }
    # Unit-test the scorer independently of the model using one alert emitted 35 min late.
    orig = frozen_replay([data])[0]
    orig["issued_at"] = iso(at.isoformat(), 35)
    orig["no_new"] = 0.0
    frames = []
    for h in range(8):
        boundary = at + timedelta(minutes=30 * (h + 1))
        wards = {uid: {"waiting": 0, "occupied": 0, "nursing_backlog_minutes": 0.0} for uid in ids}
        frames.append(
            {"at": boundary.isoformat(), "available_at": boundary.isoformat(), "wards": wards}
        )
    # Construct an initially quiet origin so that the first rise is exactly H+30.
    orig["initial"] = [[0.0, 0.0, 0.0] for _ in ids]
    frames[0]["wards"][ids[0]]["waiting"] = int(orig["limits"][0][0])
    s = score_replay(
        [orig],
        [
            {
                "hospital_id": orig["hospital_id"],
                "origin_at": orig["origin_at"],
                "frames": frames,
                "new_action_during_followup": False,
            }
        ],
    )
    probe["isolated_scoring_counterexample"] = {
        "simulated_issue_offset": 35,
        "first_target_offset": 30,
        "reported_lead_minutes": s["first_observed_lead_minutes_median"],
        "signed_time_to_target_at_issue_minutes": -5,
        "true_alert_counter": s["counts"]["true_alert"],
    }
    assert s["first_observed_lead_minutes_median"] == 30
    Path(sys.argv[1]).write_text(json.dumps(probe, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
