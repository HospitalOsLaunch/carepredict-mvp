"""Regression tests for the hostile review: censoring, leakage, observability, statistics."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from hospitalos.twin.augment import replay_episode, snapshot
from hospitalos.twin.calibrate import RecordSet, as_of, observed_occupancy, to_records
from hospitalos.twin.contract import StayExport, load_export, parse_instant
from hospitalos.twin.env import DigitalTwin, TwinConfig, TwinState
from hospitalos.twin.evaluate import sanitize, spearman, t_interval
from hospitalos.twin.policy import (
    SoftmaxPolicy,
    expert_rule,
    features,
    hosting_and_downstream_rule,
    hosting_rule,
)
from hospitalos.twin.pseudonymize import PseudonymizationPolicy, Pseudonymizer, load_key
from hospitalos.twin.sdpo import SDPOConfig, collect_sample, student_loss_and_grad

from .conftest import KEY


def test_extraction_is_right_censored_not_truncated(
    raw_dir: Path, raw_export: StayExport, pseudo_dir: Path, records: RecordSet
) -> None:
    end = parse_instant(json.loads((raw_dir / "extraction.json").read_text())["extraction_end"])
    assert raw_export.extraction_end == end.astimezone(dt.UTC)
    assert raw_export.censored > 0  # stays in progress at extraction are kept
    assert all(s.exit is None or s.exit <= end for s in raw_export.stays)
    pseudo = load_export(pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv")
    assert pseudo.censored > 0 and (pseudo_dir / "extraction.json").exists()
    assert any(r.censored for r in records.records)
    early = load_export(
        raw_dir / "sejours.csv", raw_dir / "capacite.csv", extraction_end=end - dt.timedelta(days=7)
    )
    assert early.rejected["horodatage_posterieur_extraction"] > 0


def test_training_view_has_no_information_after_the_cutoff(raw_export: StayExport) -> None:
    origin = to_records(raw_export).origin
    cutoff = origin + dt.timedelta(weeks=5)
    seen = as_of(raw_export, cutoff)
    instants = [t for s in seen.stays for t in (s.arrival, s.admission, s.decision, s.exit) if t]
    assert max(instants) < cutoff
    late = dt.timedelta(hours=7)
    altered = replace(
        raw_export,
        stays=tuple(
            replace(
                s,
                decision=s.decision + late if s.decision and s.decision >= cutoff else s.decision,
                exit=s.exit + late if s.exit and s.exit >= cutoff else s.exit,
            )
            for s in raw_export.stays
        ),
    )
    assert as_of(altered, cutoff) == seen  # the future cannot leak into training
    train = to_records(seen)
    assert train.hours == 168 * 5 and train.origin == origin


def test_records_do_not_depend_on_the_secret_key_or_shift(
    raw_export: StayExport, records: RecordSet
) -> None:
    policy = PseudonymizationPolicy()
    other, _ = Pseudonymizer(b"z" * 40, "another-site", policy).apply(raw_export)
    again = to_records(other)
    assert again.records == records.records and again.capacity == records.capacity
    assert again.hours == records.hours
    assert (again.origin - records.origin) % dt.timedelta(weeks=1) == dt.timedelta(0)
    raw = to_records(raw_export)  # hourly floor and shift only move instants on the grid
    times = [(r.arrival_h, r.observed_admission_h, r.observed_exit_h) for r in raw.records]
    assert times == [
        (r.arrival_h, r.observed_admission_h, r.observed_exit_h) for r in records.records
    ]


def test_replay_starts_from_the_observed_census(records: RecordSet) -> None:
    hour = 168 * 3
    initial = snapshot(records, hour, np.random.default_rng(0))
    census = np.zeros(len(records.units), dtype=np.int64)
    for patient in initial:
        if patient.host >= 0:
            census[patient.host] += 1
    observed = observed_occupancy(records)[:, hour - 1]
    assert np.abs(census - observed).sum() <= max(2, 0.02 * observed.sum())
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    assert twin.initial_state().present() == census.sum()
    with pytest.raises(ValueError):
        snapshot(records, 168 * records.burn_in_weeks - 1, np.random.default_rng(0))


def _busy(twin: DigitalTwin) -> TwinState:
    state = twin.reset()
    while twin.mask(state).sum() < 4 or not state.queue:
        twin.step(state, 0)
    return state


def test_decisions_depend_on_observable_information_only(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state = _busy(twin)
    hidden = state.clone()
    rng = np.random.default_rng(4)
    for patient in [p for unit in hidden.units for p in unit] + hidden.queue:
        if patient.clinical_left > 0:  # keep the observable "medically cleared" status
            patient.clinical_left += int(rng.integers(1, 200))
        patient.aval_left += int(rng.integers(1, 200))
        patient.u_effect = float(rng.random())
    assert np.array_equal(features(twin, state), features(twin, hidden))
    assert np.array_equal(twin.mask(state), twin.mask(hidden))
    theta = np.random.default_rng(5).normal(size=SoftmaxPolicy().theta.shape)
    for factory in (
        expert_rule,
        hosting_rule(0),
        hosting_and_downstream_rule(2),
        SoftmaxPolicy(theta).greedy,
    ):
        assert factory(twin)(state) == factory(twin)(hidden)


def test_hosting_rule_hosts_the_head_of_queue_after_its_threshold(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state = twin.reset()
    while not twin.done(state):
        head = state.queue[0] if state.queue else None
        others = [u for u in range(twin.U) if head and u != head.unit_req]
        if head and any(twin.free_beds(state, u) > 0 for u in others):
            break
        twin.step(state, 0)
    assert head is not None and not twin.done(state)
    action = hosting_rule(head.waited)(twin)(state)
    decoded = twin.decode(action)
    assert decoded is not None and decoded[0] == "heberger" and decoded[1] != head.unit_req
    assert hosting_rule(head.waited + 1)(twin)(state) == 0


def test_policies_act_only_until_the_decision_end(records: RecordSet) -> None:
    episode = replay_episode(records, 3, 1, tail_h=24)
    assert episode.hours == 192 and episode.decision_end == 168
    twin = DigitalTwin(episode, TwinConfig())
    asked: list[int] = []

    def spy(state: TwinState) -> int:
        asked.append(state.t)
        return 0

    state = twin.reset()
    twin.rollout(state, spy)
    assert max(asked) == 167 and state.t == 192


def test_ppo_clipping_stops_the_rl_gradient_outside_the_trust_region(
    records: RecordSet,
) -> None:
    config = SDPOConfig(group_size=8, rl_weight=1.0, l2=0.0)
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state = _busy(twin)
    sample, _ = collect_sample(
        twin, state, SoftmaxPolicy(), np.random.default_rng(0), config, lambda s: 0
    )
    zero = np.zeros_like(SoftmaxPolicy().theta)
    advantage = sample.reward[sample.group] - sample.reward[sample.group].mean()
    assert np.any(advantage != 0)
    losses, grad = student_loss_and_grad(zero, [sample], config)  # on-policy: ratio = 1
    assert losses["rl"] == pytest.approx(-float(advantage.mean()), abs=1e-12)
    assert np.abs(grad).sum() > 0
    # behaviour policy such that every sampled action already left the trust region in the
    # direction its advantage pushes: the clipped surrogate is flat, so no gradient at all
    eps = config.clip_ratio
    stale = sample.behavior.copy()
    for a, adv in zip(sample.group, advantage, strict=True):
        stale[a] = sample.behavior[a] / (1 + 2 * eps if adv >= 0 else 1 - 2 * eps)
    clipped_losses, clipped = student_loss_and_grad(zero, [replace(sample, behavior=stale)], config)
    assert np.allclose(clipped, 0.0)
    bound = np.where(advantage >= 0, 1 + eps, 1 - eps)
    assert clipped_losses["rl"] == pytest.approx(-float(np.mean(bound * advantage)))


def test_student_interval_tied_ranks_and_strict_json() -> None:
    values = np.array([1.0, 2.0, 3.0, 4.0])
    low, high = t_interval(values)
    half = 3.182 * values.std(ddof=1) / 2.0
    assert low == pytest.approx(2.5 - half) and high == pytest.approx(2.5 + half)
    assert t_interval(np.array([1.0])) == (None, None)
    assert spearman(np.array([1.0, 1.0, 2.0]), np.array([5.0, 5.0, 9.0])) == pytest.approx(1.0)
    assert spearman(np.ones(3), np.arange(3.0)) is None
    clean = sanitize({"a": [float("nan"), 1.0], "b": {"c": float("inf")}, "d": (np.float64(2),)})
    assert clean == {"a": [None, 1.0], "b": {"c": None}, "d": [2.0]}
    json.dumps(clean, allow_nan=False)


def test_key_file_newline_and_unambiguous_token_framing(tmp_path: Path) -> None:
    plain, newline = tmp_path / "plain", tmp_path / "newline"
    plain.write_bytes(KEY)
    newline.write_bytes(KEY + b"\r\n")
    assert load_key(plain) == load_key(newline) == KEY
    policy = PseudonymizationPolicy()
    tokens = Pseudonymizer(KEY, "s", policy)
    assert tokens.token("S", "ab", "c") != tokens.token("S", "a", "bc")
    assert Pseudonymizer(KEY, "s|x", policy).token("S", "y", "z") != Pseudonymizer(
        KEY, "s", policy
    ).token("S", "x|y", "z")
