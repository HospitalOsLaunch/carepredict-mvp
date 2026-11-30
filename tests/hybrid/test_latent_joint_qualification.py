from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hospitalos.latent_world import learning
from hospitalos.latent_world.learning import OnlineWorld, scenario_channel
from hospitalos.latent_world.scenario_archive import register_heads
from hospitalos.latent_world.scenarios import heads
from scripts.evaluate_latent_factual_decisions import observed_frames
from scripts.evaluate_latent_issued_plans import issued
from scripts.evaluate_latent_live_risk import deliver_outcome, factual_truth
from scripts.latent_bed_turnover_data import realized, shifts
from scripts.latent_joint_qualification import QualificationGate
from scripts.replay_latent_shifts import from_archive


def test_head_binding_cutoff_channel_hospital_and_immutable_issue(tmp_path: Path) -> None:
    req, later, *rest = shifts(6150, training=False)
    path = tmp_path / "versions.sqlite"
    world = OnlineWorld(path, Path(learning.__file__).with_name("synthetic_initial.pt"))
    hospital = req.origin.hospital_id
    channel = scenario_channel(req)
    original = issued(req, path, True, use_request_plans=True)
    graph = original["graph_sha256"]
    raw = deepcopy(heads())
    raw["turnover_readouts"]["work_only"]["admit"][0] += 1.0
    trained, available = req.origin.at, later.origin.at
    with pytest.raises(ValueError, match="required inputs"):
        register_heads(world, hospital, channel, graph, raw, available, trained)
    with pytest.raises(ValueError, match="declared graph"):
        register_heads(world, hospital, channel, "1" * 64, raw, trained, available)
    bound = register_heads(world, hospital, channel, graph, raw, trained, available)
    assert register_heads(world, hospital, channel, graph, raw, trained, available) == bound
    with pytest.raises(ValueError, match="Conflicting"):
        register_heads(world, hospital, channel, graph, heads(), trained, available)
    # A fresh packet at an earlier decision cannot pick up the future fit, even after registration.
    earlier = req.model_copy(update={"seed": req.seed + 1})
    assert (
        issued(earlier, path, True, use_request_plans=True)["heads_sha256"]
        == original["heads_sha256"]
    )
    assert issued(req, path, True, use_request_plans=True) == original
    fit = issued(later, path, True, use_request_plans=True)
    assert fit["heads_sha256"] == bound != original["heads_sha256"]
    assert fit["heads_reference_graph_sha256"] == fit["graph_sha256"] == graph
    assert fit["heads_trained_until"] == trained.isoformat()
    assert fit["heads_available_at"] == available.isoformat()
    assert from_archive(fit)["bundle_id"] == fit["bundle_id"]
    for change in (
        {"heads_reference_graph_sha256": "9" * 64},
        {"heads_available_at": (available + timedelta(seconds=1)).isoformat()},
        {"heads_trained_until": None},
    ):
        with pytest.raises(ValueError, match="incompatible"):
            from_archive({**fit, **change})
    with_new_readout = rest[0].model_copy(update={"flow_readout": "full_state"})
    assert (
        issued(with_new_readout, path, True, use_request_plans=True)["heads_sha256"]
        == original["heads_sha256"]
    )
    other = later.model_copy(
        update={"origin": later.origin.model_copy(update={"hospital_id": "unrelated-site"})}
    )
    assert (
        issued(other, path, True, use_request_plans=True)["heads_sha256"]
        == original["heads_sha256"]
    )
    frames = observed_frames(req, realized(req, None, 4801), timedelta(minutes=2))
    receipt = deliver_outcome(path, factual_truth(original, "no_op", frames), 0)
    assert receipt["model_version"] == 1
    assert register_heads(world, hospital, channel, graph, raw, trained, available) == bound
    newer = issued(rest[1], path, True, use_request_plans=True)
    assert newer["graph_sha256"] != graph and newer["heads_sha256"] == original["heads_sha256"]
    assert issued(later, path, True, use_request_plans=True) == fit


def test_qualification_uses_disjoint_past_pairs_and_reverses_a_promotion() -> None:
    at = datetime(2026, 6, 1, tzinfo=UTC)
    gate = QualificationGate()

    def pair(index: int, values: list[float]) -> tuple[dict[str, Any], dict[str, Any], datetime]:
        issue = at + timedelta(hours=5 * index, seconds=1)
        base = {
            "hospital_id": "h",
            "forecast_id": str(index),
            "issued_at": issue.isoformat(),
            "executed_plan_id": "no_op",
            "controls_sha256": "w",
            "input_sha256": str(index),
            "bundle_id": "fixed",
            "units": {"u": {"brier": [0.2, 0.2, 0.2]}},
        }
        return (
            base,
            {**base, "bundle_id": "candidate", "units": {"u": {"brier": values}}},
            issue + timedelta(hours=4),
        )

    assert not gate.choose(at)["use_candidate"]
    first = pair(0, [0.1, 0.1, 0.1])
    gate.record(*first)
    with pytest.raises(ValueError, match="Repeated"):
        gate.record(*first)
    assert not gate.choose(at + timedelta(hours=5))["use_candidate"]
    second = pair(1, [0.2, 0.1, 0.2])
    with pytest.raises(ValueError, match="changed bundle"):
        gate.record(second[0], {**second[1], "bundle_id": "other"}, second[2])
    gate.record(*second)
    with pytest.raises(ValueError, match="available"):
        gate.choose(second[2] - timedelta(seconds=1))
    up = gate.choose(second[2])
    assert up["decision"] == "promote" and up["use_candidate"] and len(up["evidence"]) == 2
    for i in (2, 3):
        gate.record(*pair(i, [0.2, 0.4, 0.2]))
    back = gate.choose(at + timedelta(hours=20))
    assert back["decision"] == "rollback" and not back["use_candidate"]
    assert {x["forecast_id"] for x in up["evidence"]}.isdisjoint(
        x["forecast_id"] for x in back["evidence"]
    )
