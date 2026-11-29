"""Combine a native H24 demand trajectory with disjoint measured background work.

Native demand covers stays and admission requests visible at the forecast origin.
Background observations must exclude those people and their admission/discharge tasks.
They cover only additive work without further competition for beds or simultaneous staff.
Each historical background/attendance block receives every native seed with equal
conditional weight. This product assumes their conditional independence given the
public origin. A staffing move changes coverage only; it cannot accelerate a clean.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from statistics import mean
from typing import Any

from hospitalos.decision_support.candidates import make_plan
from hospitalos.decision_support.contracts import PublicSnapshot
from hospitalos.decision_support.reference_forecaster import (
    ForecastConfig,
    Run,
    check_invariants,
)

from .admission_guard import AdmissionGuard
from .contract import Closed
from .network_dynamics import NetworkScenario
from .placement import WardPlacementPolicy
from .placement_forecast import WardForecaster


class WardPatientWorkload(Closed):
    unit_id: str
    native_seeds: tuple[int, ...]
    # Each entry corresponds to [as_of+h, as_of+h+1h).
    expected_admissions: tuple[float, ...]
    expected_in_unit_minutes: dict[str, tuple[float, ...]]
    expected_uncovered_waiting_minutes: tuple[float, ...]


def native_workload(
    units: Mapping[str, PublicSnapshot],
    profile: Mapping[str, Any],
    hours: int,
    admission_guard: AdmissionGuard | None,
    placement: Mapping[str, WardPlacementPolicy] | None = None,
) -> tuple[dict[str, list[Run]], tuple[WardPatientWorkload, ...], tuple[str, ...]]:
    seeds = tuple(profile["forecast"]["selection_seeds"])
    if not seeds or len(set(seeds)) != len(seeds):
        raise ValueError("The H24 sampling policy requires distinct seeds")
    draws = {}
    diagnostics = []
    issues: set[str] = set()
    for uid, snap in units.items():
        cfg = ForecastConfig(profile, None, seeds, snap.as_of, hours)
        reference = make_plan(snap, "auto", (), "Pratique habituelle")
        runs = WardForecaster((placement or {}).get(uid)).runs(snap, reference, cfg)
        draws[uid] = runs
        if admission_guard is not None:
            issues.update(admission_guard.reasons(snap, runs))
        for run in runs:
            errors = [*run.violations, *check_invariants(snap, snap.as_of, run, False)]
            issues.update(f"native_patient_trajectory:{uid}:{error}" for error in errors)
        admissions = [Counter(r.admissions.values()) for r in runs]
        diagnostics.append(
            WardPatientWorkload(
                unit_id=uid,
                native_seeds=seeds,
                expected_admissions=tuple(mean(c[h] for c in admissions) for h in range(hours)),
                expected_in_unit_minutes={
                    sk: tuple(mean(r.demand[sk][h] for r in runs) for h in range(hours))
                    for sk in runs[0].demand
                },
                expected_uncovered_waiting_minutes=tuple(
                    mean(r.uncovered_waiting[h] for r in runs) for h in range(hours)
                ),
            )
        )
    return draws, tuple(diagnostics), tuple(sorted(issues))


def combine_with_background(
    blocks: Sequence[NetworkScenario], native: Mapping[str, list[Run]], seeds: Sequence[int]
) -> list[NetworkScenario]:
    """Plan-independent physical scenarios. Relative weights normalize in assess_network."""
    combined = []
    for block in blocks:
        for i, seed in enumerate(seeds):
            cells = tuple(
                cell.model_copy(
                    update={
                        "base_minutes": cell.base_minutes
                        + native[cell.unit_id][i].demand[cell.skill][cell.hour]
                    }
                )
                for cell in block.cells
            )
            combined.append(
                NetworkScenario(
                    scenario_id=f"{block.scenario_id}:h24:{seed}",
                    weight=block.weight / len(seeds),
                    mobile_states=block.mobile_states,
                    cells=cells,
                    waiting_minutes={
                        uid: tuple(runs[i].uncovered_waiting) for uid, runs in native.items()
                    },
                )
            )
    return combined
