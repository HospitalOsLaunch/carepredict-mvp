"""Bench v2 (preregistered): early downstream request, observability, faithful usual practice,
effect prior and past-only aggregates."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from hospitalos.twin.augment import (
    Episode,
    InitialPatient,
    Perturbation,
    bootstrap_episode,
    parametric_episode,
    replay_episode,
    stressed_replay,
)
from hospitalos.twin.calibrate import (
    QUANTILES,
    RecordSet,
    as_of,
    calibrate,
    clinical_medians,
    hosting_delay_quantiles,
    to_records,
)
from hospitalos.twin.contract import DESTINATIONS, StayExport
from hospitalos.twin.env import (
    ACTION_TYPES,
    DigitalTwin,
    TwinConfig,
    TwinState,
    counterfactual_returns,
    sample_effects,
    usual_practice,
)
from hospitalos.twin.policy import (
    FEATURES,
    SoftmaxPolicy,
    combined_rule,
    expert_rule,
    features,
    hosting_and_downstream_rule,
    hosting_rule,
    request_ratio,
    request_rule,
)


def _patient(
    pid: int,
    clinical_left: int,
    aval_left: int,
    destination: str = "smr",
    u_signal: float = 0.1,
    admitted_h: int = -5,
    unit: int = 0,
    host: int | None = None,
    u_host: float = 0.5,
) -> InitialPatient:
    return InitialPatient(
        pid=pid,
        unit_req=unit,
        host=unit if host is None else host,
        clinical_left=clinical_left,
        aval_left=aval_left,
        waited=0,
        admitted_h=admitted_h if (host is None or host >= 0) else 0,
        cleared_h=None,
        u_effect=0.5,
        destination=DESTINATIONS.index(destination),
        u_signal=u_signal,
        u_host=u_host,
    )


def _episode(
    initial: Iterable[InitialPatient],
    hours: int = 96,
    beds: tuple[int, ...] = (10,),
    medians: tuple[float, ...] | None = None,
) -> Episode:
    return Episode(
        arrivals=tuple(() for _ in range(hours)),
        capacity=np.tile(np.asarray(beds, dtype=np.int64)[:, None], (1, hours)),
        warmup_h=0,
        label="test",
        initial=tuple(initial),
        clinical_median_h=medians or tuple(50.0 for _ in beds),
    )


def _present(state: TwinState, pid: int) -> bool:
    return any(p.pid == pid for unit in state.units for p in unit)


def _exit_hour(
    episode: Episode, config: TwinConfig, request_at: int | None
) -> tuple[int, TwinState]:
    """Hour at which patient 1 leaves, with an optional downstream request for him."""
    twin = DigitalTwin(episode, config)
    state = twin.initial_state()
    while not twin.done(state):
        action = twin.encode("demander_aval", 0) if state.t == request_at else 0
        twin.step(state, action)
        twin.check(state)
        if not _present(state, 1):
            return state.t - 1, state
    raise AssertionError("patient still present at the episode end")


def test_action_ids_of_the_v1_levers_are_stable() -> None:
    twin = DigitalTwin(_episode([], beds=(3, 4, 5)), TwinConfig())
    assert ACTION_TYPES[:3] == ("accelerer_aval", "ouvrir_lit", "heberger")
    assert twin.n_actions == 1 + 4 * 3
    for u in range(3):
        assert twin.encode("accelerer_aval", u) == 1 + u
        assert twin.encode("ouvrir_lit", u) == 4 + u
        assert twin.encode("heberger", u) == 7 + u
        assert twin.encode("demander_aval", u) == 10 + u
        assert twin.decode(10 + u) == ("demander_aval", u)


@pytest.mark.parametrize("request_at", [0, 3, 9])
def test_early_request_with_a_later_offer_gains_d_minus_t_r(request_at: int) -> None:
    # cleared at d = 9, observed downstream delay D = 30: usual exit at d + D = 39
    episode = _episode([_patient(1, clinical_left=10, aval_left=30)])
    config = TwinConfig()
    usual, base = _exit_hour(episode, config, None)
    early, state = _exit_hour(episode, config, request_at)
    d = 9
    assert usual == d + 30
    assert early == request_at + 30  # the offer hour t_r + D
    assert usual - early == d - request_at
    assert state.totals["requests"] == 1
    assert state.totals["requests_effective"] == float(request_at < d)
    assert base.totals["aval_bed_h"] - state.totals["aval_bed_h"] == d - request_at
    assert state.totals["reward"] == pytest.approx(-config.w_request)
    assert base.totals["reward"] == 0.0


@pytest.mark.parametrize("aval_left", [5, 9])
def test_offer_before_the_decision_is_lost_unless_held(aval_left: int) -> None:
    # cleared at d = 9; offer at 0 + D <= d (D = 9: the offer comes at the decision hour,
    # declared on the "before" side of the preregistered rule)
    episode = _episode([_patient(1, clinical_left=10, aval_left=aval_left)])
    usual, _ = _exit_hour(episode, TwinConfig(), None)
    lost, state = _exit_hour(episode, TwinConfig(), 0)
    held, kept = _exit_hour(episode, TwinConfig(offer_held=True), 0)
    assert usual == lost == 9 + aval_left
    assert state.totals["requests_effective"] == 0 and state.totals["requests"] == 1
    assert held == 9  # leaves at the decision
    assert kept.totals["requests_effective"] == 1
    assert state.totals["reward"] == kept.totals["reward"] == pytest.approx(-0.5)


def test_wrong_orientation_has_no_effect_but_costs_the_request() -> None:
    # no true need (home), predicted "downstream" because u_signal >= accuracy
    episode = _episode(
        [_patient(1, clinical_left=10, aval_left=12, destination="domicile", u_signal=0.9)]
    )
    usual, base = _exit_hour(episode, TwinConfig(), None)
    requested, state = _exit_hour(episode, TwinConfig(), 0)
    assert usual == requested == 21
    assert state.totals["reward"] - base.totals["reward"] == pytest.approx(-0.5)
    assert state.totals["requests_effective"] == 0
    # true need but predicted "home": not a target at all
    hidden = DigitalTwin(_episode([_patient(1, 10, 12, "smr", u_signal=0.9)]), TwinConfig())
    start = hidden.initial_state()
    assert hidden.request_candidate(start, 0) is None
    assert not hidden.mask(start)[hidden.encode("demander_aval", 0)]


def test_request_targets_the_longest_observable_stay_once() -> None:
    episode = _episode(
        [
            _patient(1, clinical_left=40, aval_left=10, admitted_h=-30),
            _patient(2, clinical_left=5, aval_left=10, admitted_h=-60),
            _patient(3, clinical_left=0, aval_left=10, admitted_h=-90),  # cleared below
        ]
    )
    twin = DigitalTwin(episode, TwinConfig())
    state = twin.initial_state()
    state.units[0][2].cleared_h = -1
    assert [p.pid for p in twin.request_eligible(state, 0)] == [1, 2]
    target = twin.request_candidate(state, 0)
    assert target is not None and target.pid == 2
    twin.step(state, twin.encode("demander_aval", 0))
    assert target.requested_h == 0
    candidate = twin.request_candidate(state, 0)
    assert candidate is not None and candidate.pid == 1


def test_daily_request_budget_is_enforced_and_refilled() -> None:
    episode = _episode([_patient(i, 200, 10, admitted_h=-i) for i in range(1, 7)], hours=48)
    twin = DigitalTwin(episode, TwinConfig(request_budget_per_day=4))
    state = twin.initial_state()
    request = twin.encode("demander_aval", 0)
    for _ in range(4):
        assert twin.mask(state)[request]
        twin.step(state, request)
    assert state.request_budget == 0 and twin.request_candidate(state, 0) is not None
    assert not twin.mask(state)[request]
    with pytest.raises(ValueError):
        twin.step(state.clone(), request)
    while state.t < 24:
        twin.step(state, 0)
    assert state.request_budget == 4 and twin.mask(state)[request]
    assert state.clone().request_budget == 4
    assert state.totals["requests"] == 4


def test_conservation_under_every_bench_v2_rule(records: RecordSet) -> None:
    episode = replay_episode(records, 3, 1, tail_h=24)
    for factory in (request_rule(0.25), combined_rule(1, 0.5)):
        for config in (TwinConfig(), TwinConfig(offer_held=True, orientation_accuracy=0.6)):
            twin = DigitalTwin(episode, config)
            state = twin.reset()
            policy = factory(twin)
            while not twin.done(state):
                twin.step(state, policy(state) if state.t < episode.decision_end else 0)
                twin.check(state)
            assert 0 < state.totals["requests"] <= 4 * 7  # daily budget over one week
            assert 0 < state.totals["requests_effective"] <= state.totals["requests"]


def _request_state(twin: DigitalTwin) -> TwinState:
    state = twin.reset()
    while not (
        state.queue
        and twin.mask(state)[[twin.encode("demander_aval", u) for u in range(twin.U)]].any()
        and twin.mask(state).sum() >= 6
    ):
        twin.step(state, 0)
    return state


def test_bench_v2_decisions_depend_on_observable_information_only(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state = _request_state(twin)
    hidden = state.clone()
    rng = np.random.default_rng(4)
    for patient in [p for unit in hidden.units for p in unit] + hidden.queue:
        if patient.clinical_left > 0:  # keep the observable "medically cleared" status
            patient.clinical_left += int(rng.integers(1, 200))
        patient.aval_left += int(rng.integers(1, 200))
        patient.need_aval = not patient.need_aval  # true need, orientation held fixed
        patient.u_signal = float(rng.random())
        patient.u_effect = float(rng.random())
        patient.u_host = float(rng.random())
        patient.host_after = int(rng.integers(0, 12))
    assert np.array_equal(features(twin, state), features(twin, hidden))
    assert np.array_equal(twin.mask(state), twin.mask(hidden))
    theta = np.random.default_rng(5).normal(size=SoftmaxPolicy().theta.shape)
    factories = [
        expert_rule,
        hosting_rule(0),
        hosting_and_downstream_rule(2),
        SoftmaxPolicy(theta).greedy,
        *(request_rule(f) for f in (0.0, 0.25, 0.5, 0.75, 1.0)),
        *(combined_rule(h, f) for h in (0, 3) for f in (0.25, 1.0)),
    ]
    for factory in factories:
        assert factory(twin)(state) == factory(twin)(hidden)
    decoded = twin.decode(request_rule(0.0)(twin)(state))
    assert decoded is not None and decoded[0] == "demander_aval"


def test_request_rule_follows_the_ratio_to_the_past_median() -> None:
    episode = _episode(
        [
            _patient(1, 100, 10, admitted_h=-50, unit=0),  # 50 h over a median of 100 h
            _patient(2, 100, 10, admitted_h=-15, unit=1),  # 15 h over a median of 20 h
        ],
        beds=(5, 5),
        medians=(100.0, 20.0),
    )
    twin = DigitalTwin(episode, TwinConfig())
    state = twin.initial_state()
    assert request_ratio(twin, state, 0) == pytest.approx(0.5)
    assert request_ratio(twin, state, 1) == pytest.approx(0.75)
    assert request_rule(0.75)(twin)(state) == twin.encode("demander_aval", 1)
    assert request_rule(0.8)(twin)(state) == 0
    assert combined_rule(0, 0.8)(twin)(state) == 0  # nobody waits: no hosting either
    psi = features(twin, state)
    row = psi[twin.encode("demander_aval", 1)]
    assert psi.shape == (twin.n_actions, len(FEATURES))
    assert row[FEATURES.index("demandables")] == pytest.approx(1 / 5)
    assert row[FEATURES.index("ecoule_max_sur_mediane")] == pytest.approx(0.75)
    assert row[FEATURES.index("budget_demandes")] == pytest.approx(1.0)
    state.request_budget = 0
    assert request_rule(0.0)(twin)(state) == 0  # the mask forbids it
    with pytest.raises(ValueError):
        features(DigitalTwin(replace(episode, clinical_median_h=()), TwinConfig()), state)


def test_branches_share_the_new_exogenous_draws(records: RecordSet) -> None:
    a, b = replay_episode(records, 3, 1, seed=11), replay_episode(records, 3, 1, seed=11)
    assert a.arrivals == b.arrivals and a.initial == b.initial
    signals = [x.u_signal for hour in a.arrivals for x in hour] + [x.u_signal for x in a.initial]
    assert len(set(signals)) == len(signals) and min(signals) >= 0.0 and max(signals) < 1.0
    twin = DigitalTwin(a, TwinConfig())
    state = _request_state(twin)
    request = next(
        twin.encode("demander_aval", u)
        for u in range(twin.U)
        if twin.mask(state)[twin.encode("demander_aval", u)]
    )
    twin.step(state, request)
    clone = state.clone()
    fields = ("need_aval", "u_signal", "oriented_aval", "requested_h", "u_host", "host_after")
    for original, copy in zip(
        [p for unit in state.units for p in unit],
        [p for unit in clone.units for p in unit],
        strict=True,
    ):
        assert all(getattr(original, f) == getattr(copy, f) for f in fields)
    assert sum(p.requested_h is not None for unit in clone.units for p in unit) == 1
    q = counterfactual_returns(twin, state, 72)
    assert np.array_equal(q, counterfactual_returns(twin, state, 72), equal_nan=True)
    for action in np.flatnonzero(twin.mask(state)):
        branch = state.clone()
        total = twin.step(branch, int(action)) + twin.rollout(branch, usual_practice, 71)
        assert q[action] == total
    # one uniform per patient couples the orientation across accuracies (common numbers)
    wrong = {accuracy: _wrongly_oriented(a, accuracy) for accuracy in (0.6, 0.95)}
    assert wrong[0.95] <= wrong[0.6] and wrong[0.95] != wrong[0.6]


def _wrongly_oriented(episode: Episode, accuracy: float) -> set[int]:
    state = DigitalTwin(episode, TwinConfig(orientation_accuracy=accuracy)).initial_state()
    return {p.pid for unit in state.units for p in unit if p.oriented_aval != p.need_aval}


def test_effect_prior_is_seeded_and_within_its_declared_ranges() -> None:
    base = TwinConfig(w_outlier=6.0, hosting_delay_quantiles=(1.0, 2.0))
    draws = [sample_effects(np.random.default_rng(s), base) for s in range(400)]
    again = [sample_effects(np.random.default_rng(s), base) for s in range(400)]
    assert draws == again
    for c in draws:
        assert 0.3 <= c.expedite_success <= 0.9
        assert isinstance(c.expedite_hours, int) and 12 <= c.expedite_hours <= 36
        assert 1.05 <= c.outlier_los_factor <= 1.4
        assert 0.6 <= c.orientation_accuracy <= 0.95
        assert c.w_outlier == 6.0 and c.hosting_delay_quantiles == (1.0, 2.0)
        assert c.request_budget_per_day == base.request_budget_per_day
    assert {c.expedite_hours for c in draws} == set(range(12, 37))
    assert 0.2 < np.mean([c.offer_held for c in draws]) < 0.4


def test_usual_practice_hosts_each_patient_after_his_own_drawn_delay() -> None:
    waiting = _patient(1, 20, 0, unit=0, host=-1, u_host=0.5)
    blocker = _patient(2, 500, 0, unit=0)
    episode = _episode([waiting, blocker], hours=24, beds=(1, 5))
    for grid, expected in (((3.0,) * len(QUANTILES), 3), ((), TwinConfig().outlier_after_h)):
        twin = DigitalTwin(episode, TwinConfig(hosting_delay_quantiles=grid))
        state = twin.initial_state()
        assert state.queue[0].host_after == expected
        while state.queue:
            twin.step(state, 0)
        assert state.t - 1 == expected and state.units[1][0].pid == 1
    grid = tuple(float(v) for v in np.linspace(0.0, 19.0, len(QUANTILES)))
    twin = DigitalTwin(episode, TwinConfig(hosting_delay_quantiles=grid))
    delays = [twin.hosting_delay(u) for u in np.linspace(0.0, 0.999, 50)]
    assert delays == sorted(delays) and delays[0] == 0 and delays[-1] == 19


def test_clinical_medians_use_past_stays_only(records: RecordSet) -> None:
    start = 168 * 4
    episode = replay_episode(records, 4, 1)
    assert episode.clinical_median_h == clinical_medians(records, before_h=start)
    future = replace(
        records,
        records=tuple(
            r if r.observed_exit_h < start else replace(r, clinical_h=3 * r.clinical_h + 7)
            for r in records.records
        ),
    )
    assert replay_episode(future, 4, 1).clinical_median_h == episode.clinical_median_h
    crisis = Perturbation(family="crise_aval", aval_scale=tuple(1.5 for _ in DESTINATIONS))
    assert stressed_replay(future, 4, 1, crisis).clinical_median_h == episode.clinical_median_h
    past = replace(
        records,
        records=tuple(
            replace(r, clinical_h=3 * r.clinical_h) if r.observed_exit_h < start else r
            for r in records.records
        ),
    )
    assert replay_episode(past, 4, 1).clinical_median_h != episode.clinical_median_h
    earlier = replay_episode(records, 4, 1, median_cutoff_h=168 * 3)
    assert earlier.clinical_median_h == clinical_medians(records, before_h=168 * 3)
    with pytest.raises(ValueError):
        replay_episode(records, 4, 1, median_cutoff_h=start + 1)
    train = records.window(0, 168 * 5)
    boot = bootstrap_episode(train, np.random.default_rng(0), weeks=1)
    assert boot.clinical_median_h == clinical_medians(train)
    calibration = calibrate(train)
    assert calibration.clinical_median_h == clinical_medians(train)
    generated = parametric_episode(calibration, np.random.default_rng(0), weeks=1)
    assert generated.clinical_median_h == calibration.clinical_median_h


def test_hosting_quantiles_are_fit_on_training_records_only(
    raw_export: StayExport, tmp_path: Path
) -> None:
    full = to_records(raw_export)
    cutoff = full.origin + dt.timedelta(weeks=6)
    train = to_records(as_of(raw_export, cutoff))
    grid = hosting_delay_quantiles(train)
    assert len(grid) == len(QUANTILES) and list(grid) == sorted(grid)
    late = dt.timedelta(hours=9)
    altered = replace(
        raw_export,
        stays=tuple(
            replace(s, admission=s.admission + late, exit=s.exit + late if s.exit else None)
            if s.admission >= cutoff
            else s
            for s in raw_export.stays
        ),
    )
    assert hosting_delay_quantiles(to_records(as_of(altered, cutoff))) == grid
    assert hosting_delay_quantiles(to_records(altered)) != hosting_delay_quantiles(full)
    assert hosting_delay_quantiles(train, k_min=10**6) == ()
    calibration = calibrate(train)
    calibration.save(tmp_path / "calibration.json")
    assert type(calibration).load(tmp_path / "calibration.json").clinical_median_h == tuple(
        round(m, 3) for m in calibration.clinical_median_h
    )


def test_policy_files_carry_the_bench_v2_version(tmp_path: Path) -> None:
    policy = SoftmaxPolicy(np.random.default_rng(0).normal(size=SoftmaxPolicy().theta.shape))
    path = tmp_path / "policy.json"
    policy.save(path)
    assert np.allclose(SoftmaxPolicy.load(path).theta, policy.theta, atol=1e-6)
    assert SoftmaxPolicy().theta.shape == (len(ACTION_TYPES), len(FEATURES))
    old = path.read_text().replace("HOSPITALOS_TWIN_POLICY_2", "HOSPITALOS_TWIN_POLICY_1")
    path.write_text(old)
    with pytest.raises(ValueError):
        SoftmaxPolicy.load(path)
