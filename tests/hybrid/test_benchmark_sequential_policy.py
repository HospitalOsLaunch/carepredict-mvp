"""Short, real closed-loop episodes and outcome-blind policy verification."""

import io
import json
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from hospitalos.latent_world.scenarios import heads
from hospitalos.latent_world.sequential_risk import (
    SampleProvenance,
    SequentialRiskBudget,
    SequentialRiskLedger,
)
from scripts import benchmark_sequential_policy as bench
from scripts.latent_bed_turnover_benchmark import graph
from scripts.sequential_calibration import NominationCase, apply_calibration, freeze_calibration
from scripts.sequential_data import MECHANISMS, SequentialWorld, observed
from scripts.sequential_forecast import MainPredictor, staffing_menu, wait_cost


@pytest.fixture
def predictor() -> MainPredictor:
    return MainPredictor(graph(), heads())


def protocol(decisions: int = 2) -> bench.Protocol:
    return bench.Protocol(
        decisions=decisions, selection_samples=8, verification_samples=32, max_seconds=120
    )


def selection_provenance(seed: int, n: int, model_hash: str) -> SampleProvenance:
    stream = f"main-scenario-numpy-seed-{seed}"
    return SampleProvenance(stream, tuple(f"{stream}/draw/{i}" for i in range(n)), model_hash)


def run(
    world: SequentialWorld,
    predictor: MainPredictor,
    *,
    arm: str = "replan_raw",
    decisions: int = 1,
    calibrations: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    choices, journal = io.StringIO(), io.StringIO()
    row, ledger = bench.run_episode(
        world,
        arm=arm,
        predictor=predictor,
        cache=bench.ForecastCache(protocol(decisions)),
        calibrations=calibrations or {},
        decisions_file=choices,
        journal_file=journal,
    )
    return (
        row,
        ledger,
        [json.loads(line) for line in choices.getvalue().splitlines()],
        [json.loads(line) for line in journal.getvalue().splitlines()],
    )


def test_maintained_policy_continues_inherited_actions_through_guard_and_tail(
    predictor: MainPredictor,
) -> None:
    world = SequentialWorld(30310, nodes=3)
    world.step(world.admissible_actions()[2])  # A confirmed two-hour loan exists before the guard.
    independent = world.clone()
    initial = independent.origin
    realized = np.stack([observed(independent.step(())) for _ in range(2)])
    tail_origin = independent.origin
    tail = np.stack([observed(independent.step(())) for _ in range(8)])
    row, ledger, choices, journal = run(world, predictor, arm="maintain", decisions=2)
    np.testing.assert_array_equal(row["guard_wait_by_unit"], wait_cost(initial, realized))
    np.testing.assert_array_equal(row["tail_wait_by_unit"], wait_cost(tail_origin, tail))
    assert row["guard_minutes"] == 60 and row["tail_minutes"] == 240
    assert row["active_commitments_at_guard_end"] == 1
    assert row["physics_max_error"] == 0 and row["interventions"] == 0
    assert row["alpha_spent"] == 0 and not ledger["verifications"]
    assert len(choices) == len(journal) == 2
    assert all(not choice["executed"] for choice in choices)
    assert journal[0]["step"]["after"] == journal[1]["step"]["before"]
    assert not world.origin.commitments  # The continuation expires the loan naturally.
    assert world.origin == independent.origin


def test_nomination_and_execution_do_not_use_hidden_mechanisms_or_retrospective_targets(
    predictor: MainPredictor,
) -> None:
    first = SequentialWorld(30311, nodes=3)
    second = SequentialWorld(30311, nodes=3, mechanism="reversed").clone(stream=81)
    assert first.origin == second.origin
    bad = {"won": False, "harmed": True, "gain": -500.0, "delta_by_unit": [500.0, 0.0, 0.0]}
    good = {"won": True, "harmed": False, "gain": 500.0, "delta_by_unit": [-500.0, 0.0, 0.0]}
    with patch.object(bench, "_truth", return_value=bad):
        _, _, a, _ = run(first, predictor)
    with patch.object(bench, "_truth", return_value=good):
        _, _, b, _ = run(second, predictor)
    assert a[0]["retrospective_fixed_plan_H4"] != b[0]["retrospective_fixed_plan_H4"]
    for field in ("proposed", "executed", "reason", "raw_success", "raw_loss", "predicted_gain"):
        assert a[0][field] == b[0][field]


def test_final_verification_uses_one_fixed_fresh_paired_family(predictor: MainPredictor) -> None:
    cache = bench.ForecastCache(protocol())
    origin = SequentialWorld(30312, nodes=3).origin
    menu = staffing_menu(origin, maximum=2)
    selected = cache.predict(predictor, origin, menu)
    provenance = selection_provenance(selected.seed, selected.samples, predictor.model_hash)
    ledger = SequentialRiskLedger(origin.hospital_id, "shift", SequentialRiskBudget(0.05, 16))
    with patch.object(predictor, "forecast", wraps=predictor.forecast) as draw:
        _, updated, result = bench.verify(
            predictor, cache, origin, menu[1], ledger, "bulletin", 0, (provenance,)
        )
    assert draw.call_count == 1
    assert draw.call_args.args == (origin, ((), menu[1]))
    assert draw.call_args.kwargs["samples"] == 32
    assert draw.call_args.kwargs["seed"] != selected.seed
    assert updated.nominations[0].fixed_samples == 32
    assert len(updated.records) == 1
    record = updated.records[0]
    assert len(record.batch.provenance.sample_ids) == 32
    assert all(len(outcome.exceedances) == 32 for outcome in record.batch.outcomes)
    assert len(record.result.local_bounds) == len(origin.wards)
    assert updated.alpha_spent == pytest.approx(0.05 / 16)
    assert result["risk_scope"] == "local_event"
    assert result["coverage_scope"] == "shift_simultaneous"
    assert not result["policy_risk_qualified"]
    assert not ledger.records and not ledger.nominations


def test_final_verification_randomness_is_identical_for_identical_observable_prefixes(
    predictor: MainPredictor,
) -> None:
    cache = bench.ForecastCache(protocol())
    origin = SequentialWorld(30313, nodes=3).origin
    menu = staffing_menu(origin, maximum=2)
    selected = cache.predict(predictor, origin, menu)
    provenance = selection_provenance(selected.seed, selected.samples, predictor.model_hash)
    outputs = []
    for label in ("standard/policy", "reversed/policy"):
        ledger = SequentialRiskLedger(origin.hospital_id, label)
        passed, updated, _ = bench.verify(
            predictor, cache, origin, menu[1], ledger, f"{label}/b0", 0, (provenance,)
        )
        record = updated.records[0]
        outputs.append(
            (passed, record.batch.provenance, record.batch.outcomes, record.result.local_bounds)
        )
    assert outputs[0] == outputs[1]


def test_unsupported_calibration_abstains_even_when_the_unseen_target_is_favourable(
    predictor: MainPredictor,
) -> None:
    calibration = freeze_calibration(
        [
            NominationCase(30200, "one-site", 0, 0, mechanism, 0.8, 0.1, True, False)
            for mechanism in MECHANISMS
        ]
    )
    good = {"won": True, "harmed": False, "gain": 1000.0, "delta_by_unit": [-1000.0, 0.0, 0.0]}
    with (
        patch.object(bench, "_truth", return_value=good),
        patch.object(bench, "apply_calibration", wraps=apply_calibration) as application,
    ):
        row, _, choices, _ = run(
            SequentialWorld(30314, nodes=3),
            predictor,
            arm="interventional_calibration",
            calibrations={"interventional": calibration},
        )
    assert row["nominations"] == 1 and row["calibration_ready"] == 0
    assert row["interventions"] == 0 and not choices[0]["executed"]
    assert not choices[0]["calibration"]["ready"]
    assert len(application.call_args.args) == 5
    assert application.call_args.args[3:] == (0, 0)  # Only observable tick and prior action count.


def test_protocol_and_arm_fail_closed_for_unsupported_requests(predictor: MainPredictor) -> None:
    with pytest.raises(ValueError):
        bench.Protocol(verification_samples=257)
    with pytest.raises(ValueError):
        run(SequentialWorld(30315, nodes=3), predictor, arm="unrecognized-policy")
