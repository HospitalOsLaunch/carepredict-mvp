"""Restricted comparison with the native main no-op calculator in its own supported space."""

from __future__ import annotations

from typing import Any

import numpy as np
import torch

from hospitalos.hybrid.models import Action
from hospitalos.hybrid.planning import PlanRequest, evaluate
from hospitalos.latent_world.model import GraphWorld
from scripts.latent_ward_stream import START, simulate_site


def comparison(model: GraphWorld) -> dict[str, Any]:
    from hospitalos.latent_world.contract import physical
    from hospitalos.latent_world.learning import BOUNDS
    from scripts.evaluate_latent_world import cost, pack, stats

    output = []
    for site in range(300, 316):
        b = simulate_site(site, 8, stream=72, dose=0.0)
        origin = b.origin(0, site, START)
        scores = []
        for i in range(8):
            if b.inherited[i].any():
                continue
            origin = b.origin(i, site, START)
            rows = origin.history[-1].wards
            facts: list[dict[str, Any]] = []
            batches = []
            for w in origin.wards:
                facts.append(
                    {"kind": "unit", "id": w.id, "staffed_beds": w.beds, "cleaning_teams": 1}
                )
                for j in range(w.beds):
                    bid = f"{w.id}-bed{j}"
                    pid = f"{w.id}-stay{j}"
                    occ = j < int(rows[w.id].occupied)
                    facts.append(
                        {
                            "kind": "bed",
                            "id": bid,
                            "unit_id": w.id,
                            "state": "occupied" if occ else "clean",
                            "occupant": pid if occ else None,
                        }
                    )
                    if occ:
                        facts.append(
                            {
                                "kind": "patient",
                                "id": pid,
                                "status": "admitted",
                                "compatible_units": [w.id],
                                "bed_id": bid,
                                "waiting_since": START,
                                "medically_cleared": None,
                            }
                        )
                for j in range(int(rows[w.id].waiting)):
                    facts.append(
                        {
                            "kind": "patient",
                            "id": f"{w.id}-q{j}",
                            "status": "waiting",
                            "compatible_units": [w.id],
                            "waiting_since": START,
                        }
                    )
                for hour in range(4):
                    # Mean-matched declared count law and uncertain clock, public at t0.
                    floor = int(w.arrivals_per_hour)
                    upper = round(10 * (w.arrivals_per_hour - floor))
                    opts = [floor + 1] * upper + [floor] * (10 - upper)
                    batches.append(
                        {
                            "id": f"{w.id}-h{hour}",
                            "minute_options": [60 * hour + n for n in [8, 23, 38, 53]],
                            "count_options": opts,
                            "compatible_units": [w.id],
                        }
                    )
            req = PlanRequest.model_validate(
                {
                    "hospital_id": origin.hospital_id,
                    "at": START,
                    "scenarios": 4,
                    "horizon_minutes": 240,
                    "expected_entities": [f"{f['kind']}:{f['id']}" for f in facts],
                    "events": [
                        {
                            "hospital_id": origin.hospital_id,
                            "event_id": f"{f['kind']}:{f['id']}",
                            "source": "synthetic",
                            "event_time": START,
                            "available_at": START,
                            "fact": f,
                        }
                        for f in facts
                    ],
                    "future": {"declared_at": START, "arrivals": batches},
                }
            )
            state = req.state()
            assert not state.issues, state.issues
            native = evaluate(state, Action(kind="no_op"), req).candidate
            assert not native.violations, native.violations
            x, y, beds = pack(b)
            x = tuple(v[i : i + 1] for v in x)
            beds = beds[i : i + 1]
            extra = 15 * sum(v.waiting for v in rows.values())
            with torch.no_grad():
                graph = float(cost(physical(model(*x, BOUNDS), beds))[0]) + extra
            target = float(cost(physical(y[i : i + 1], beds))[0]) + extra
            scores.append([abs(native.mean_waiting_patient_minutes - target), abs(graph - target)])
        if scores:
            output.append(scores)
    means = [np.mean(s, 0) for s in output]
    return {
        "origins": sum(map(len, output)),
        "sites": len(means),
        "scenarios_main": 4,
        "mae_patient_minutes_main_then_graph": stats(means),
        "limitation": (
            "No inherited loan, no observed individual discharge clearance; main "
            "receives instantaneous anonymous mapped census and a mean-matched arrival "
            "law. The graph receives a 3h ward series and learns discharges "
            "statistically. Main uses event time, label uses trapezoidal 30-minute "
            "waiting. System-level, non-isoinformative comparison."
        ),
    }
