"""Controls on the original 144-origin synthetic holdout and on the existing temporal API."""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import numpy as np
import torch

from hospitalos.latent_world.contract import Commitment, ForecastRequest, tensors
from hospitalos.latent_world.scenarios import common_tape, first_incident, heads, simulate
from scripts.latent_flow_benchmark import ROOT, learning, make_requests, meter


def main() -> None:
    torch.set_num_threads(1)
    model = learning.load_net(
        learning.decode_blob((ROOT / "synthetic_initial.pt").read_bytes())["weights"]
    )
    groups = {t: Counter() for t in [0, 7, 35, 65]}
    for site in range(180, 192):
        for j, req in enumerate(make_requests(site, 12, 87)):
            truth, _ = meter(req, (), 1_910_000 + 31 * site + j)
            y, _ = first_incident(req, truth[:, None])
            arr = simulate(req, model, (), heads(), common_tape(req, heads()))
            pred, pnone = first_incident(req, arr)
            guess = np.argmax(np.r_[pred.ravel(), pnone])
            right = bool(guess < y.size and y.ravel()[guess] > 0)
            step = int(np.flatnonzero(y.sum((1, 2)))[0])
            end = (step + 1) * 30
            for delay, counts in groups.items():
                category = (
                    "already_ended"
                    if end <= delay
                    else "straddles"
                    if 30 * step < delay
                    else "future"
                )
                counts[category + "_windows"] += 1
                counts[category + "_exact_prior_forecast"] += int(right)
    assert groups[0]["future_exact_prior_forecast"] == 59
    req = make_requests(181, 1, 87)[0]
    o = req.origin
    m = req.plans[0].moves[0]
    c = Commitment(
        **{**m.model_dump(), "start_min": 0.0, "end_min": 60.0},
        available_at=o.at - timedelta(minutes=15),
        commitment_id="fixed-end",
    )
    fc = ForecastRequest(origin=o.model_copy(update={"commitments": (c,)}))
    # Send two independent legal native snapshots; only their time anchor differs by seven minutes.
    shifted = o.model_copy(
        update={
            "at": o.at + timedelta(minutes=7),
            "history": tuple(
                f.model_copy(
                    update={
                        "at": f.at + timedelta(minutes=7),
                        "available_at": f.available_at + timedelta(minutes=7),
                    }
                )
                for f in o.history
            ),
            "commitments": (c,),
        }
    )
    newer = ForecastRequest.model_validate({"origin": shifted.model_dump()})
    control = tensors(fc)[0][3]
    assert torch.equal(control, tensors(newer)[0][3])
    fixed_end = {
        "same_commitment_id": c.commitment_id,
        "end_if_carried_at_first_origin": (o.at + timedelta(minutes=c.end_min)).isoformat(),
        "end_if_same_relative_record_carried_to_new_origin": (
            shifted.at + timedelta(minutes=c.end_min)
        ).isoformat(),
        "numeric_control_equal": True,
    }
    # Construct an observed historical threshold crossing with constant subsequent physical state.
    uid = o.wards[0].id
    threshold = req.thresholds[uid].queue_patients
    raw = req.model_dump()
    raw["origin"]["history"][-2]["wards"][uid]["waiting"] = threshold - 1
    raw["origin"]["history"][-1]["wards"][uid]["waiting"] = threshold
    r = type(req).model_validate(raw)
    first = np.array(
        [
            [
                getattr(r.origin.history[-1].wards[w.id], k)
                for k in ("waiting", "occupied", "nursing_backlog_minutes")
            ]
            for w in r.origin.wards
        ]
    )
    _, none = first_incident(r, np.broadcast_to(first, (8, 1, *first.shape)))
    assert none == 1.0
    Path(sys.argv[1]).write_text(
        json.dumps(
            {
                "holdout_144_reclassification": groups,
                "carried_relative_commitment": fixed_end,
                "observed_onset_before_origin": {
                    "last_two_queue_readings": [threshold - 1, threshold],
                    "threshold": threshold,
                    "unchanged_future_no_new_incident_probability": none,
                },
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
