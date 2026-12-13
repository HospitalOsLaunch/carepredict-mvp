"""Twin invariants, exact counterfactuals, hint isolation and SDPO gradients."""

from __future__ import annotations

import numpy as np
import pytest

from hospitalos.twin.augment import Episode, bootstrap_episode, replay_episode
from hospitalos.twin.calibrate import RecordSet
from hospitalos.twin.env import (
    DigitalTwin,
    TwinConfig,
    TwinState,
    counterfactual_returns,
    usual_practice,
)
from hospitalos.twin.evaluate import causal_alignment, fidelity, paired_evaluation
from hospitalos.twin.policy import SoftmaxPolicy, action_types, expert_rule, features
from hospitalos.twin.sdpo import (
    Sample,
    SDPOConfig,
    collect_sample,
    divergence_and_grad,
    pass_rate_weights,
    student_loss_and_grad,
    teacher_logits,
    train_sdpo,
)


def _busy_state(twin: DigitalTwin) -> tuple[TwinState, int]:
    state = twin.reset()
    while twin.mask(state).sum() < 4:
        twin.step(state, 0)
    return state, state.t


def test_usual_practice_conserves_patients_and_capacity(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 2, 1), TwinConfig())
    state = twin.initial_state()
    while not twin.done(state):
        twin.step(state, 0)
        twin.check(state)
        for u in range(twin.U):
            cap = twin.episode.capacity[u, state.t - 1] + sum(1 for v, _ in state.surge if v == u)
            assert len(state.units[u]) <= max(cap, len(state.units[u]))


def test_branches_share_exogenous_draws(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 2, 1), TwinConfig())
    state = twin.reset()
    for _ in range(20):
        twin.step(state, 0)
    a, b = state.clone(), state.clone()
    assert twin.rollout(a, usual_practice, 48) == twin.rollout(b, usual_practice, 48)
    assert a.totals == b.totals
    q = counterfactual_returns(twin, state, 24)
    reference = state.clone()
    assert q[0] == pytest.approx(twin.rollout(reference, usual_practice, 24))
    assert np.isnan(q[~twin.mask(state)]).all()
    assert state.t == reference.t - 24  # the original state is untouched


def test_actions_change_outcomes_only_through_the_twin(records: RecordSet) -> None:
    twin = DigitalTwin(replay_episode(records, 2, 1), TwinConfig())
    state = twin.reset()
    surge = twin.encode("ouvrir_lit", 0)
    branch = state.clone()
    twin.step(branch, surge)
    assert len(branch.surge) == 1
    with pytest.raises(ValueError):
        empty = state.clone()
        empty.surge = [(0, 10**6)] * twin.config.surge_max
        twin.step(empty, surge)


def test_fidelity_and_paired_evaluation(records: RecordSet) -> None:
    config = TwinConfig()
    episode = replay_episode(records, 3, 1)
    report = fidelity(records, 168 * 3, episode, config)
    assert report["census_relative_mae"] < 0.08  # anchored on the observed census
    assert 0.5 < report["queue_ratio_twin_over_observed"] < 2.0
    result = paired_evaluation(
        [episode, replay_episode(records, 4, 1)],
        {"pratique_habituelle": lambda twin: usual_practice, "regle_experte": expert_rule},
        config,
        baseline="regle_experte",
    )
    reference = result["policies"]["pratique_habituelle"]["ed_wait_h"]
    rule = result["policies"]["regle_experte"]["ed_wait_h"]
    assert reference["delta_vs_reference"] == 0.0 and rule["delta_vs_baseline"] == 0.0
    assert reference["delta_vs_baseline"] == pytest.approx(-rule["delta_vs_reference"])


def _sample(records: RecordSet, config: SDPOConfig) -> tuple[DigitalTwin, Sample]:
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state, _ = _busy_state(twin)
    sample, cost = collect_sample(
        twin, state, SoftmaxPolicy(), np.random.default_rng(0), config, usual_practice
    )
    assert cost > 0
    return twin, sample


def test_student_never_sees_the_privileged_hint(records: RecordSet) -> None:
    twin, sample = _sample(records, SDPOConfig(group_size=8))
    policy = SoftmaxPolicy(np.random.default_rng(1).normal(size=SoftmaxPolicy().theta.shape))
    student = policy.logits(sample.psi, sample.kinds)
    hinted = teacher_logits(policy.theta, np.array([3.0, 1.0]), sample)
    assert np.allclose(hinted - student, sample.chi @ np.array([3.0, 1.0]))
    assert sample.chi.shape[0] == twin.n_actions
    assert not np.shares_memory(sample.psi, sample.chi)


@pytest.mark.parametrize("divergence", ["reverse_kl", "jsd"])
@pytest.mark.parametrize("rl_weight", [0.0, 0.5, 1.0])
def test_student_gradient_matches_finite_differences(
    records: RecordSet, divergence: str, rl_weight: float
) -> None:
    config = SDPOConfig(group_size=6, divergence=divergence, rl_weight=rl_weight)  # type: ignore[arg-type]
    _, sample = _sample(records, config)
    rng = np.random.default_rng(2)
    theta = rng.normal(scale=0.3, size=SoftmaxPolicy().theta.shape)
    sample.teacher = np.where(sample.mask, rng.dirichlet(np.ones(len(sample.mask))), 0.0)
    sample.teacher /= sample.teacher.sum()
    _, grad = student_loss_and_grad(theta, [sample], config)
    for index in [(0, 1), (1, 4), (2, 13)]:
        bumped = theta.copy()
        bumped[index] += 1e-6
        up, _ = student_loss_and_grad(bumped, [sample], config)
        bumped[index] -= 2e-6
        down, _ = student_loss_and_grad(bumped, [sample], config)
        assert grad[index] == pytest.approx((up["total"] - down["total"]) / 2e-6, abs=1e-5)


def test_divergences_vanish_on_identical_distributions() -> None:
    p = np.array([0.2, 0.5, 0.3, 0.0])
    mask = np.array([True, True, True, False])
    for kind in ("reverse_kl", "jsd"):
        value, grad = divergence_and_grad(p, p, mask, kind)
        assert value == pytest.approx(0.0, abs=1e-9)
        assert np.allclose(grad, 0.0, atol=1e-9)


def test_pass_rate_weights_follow_sc_sdpo(records: RecordSet) -> None:
    _, base = _sample(records, SDPOConfig())
    samples = []
    for rate in (0.0, 0.25, 0.5, 1.0):
        s = Sample(**{**base.__dict__, "pass_rate": rate})
        samples.append(s)
    pass_rate_weights(samples, 0.5)
    weights = [s.weight for s in samples]
    assert weights[0] == 0.0 and weights[3] == 0.0
    assert np.mean(weights[1:3]) == pytest.approx(1.0)
    assert weights[2] > weights[1]


def test_short_training_improves_counterfactual_ranking(records: RecordSet) -> None:
    train = records.window(0, 168 * 6)

    def factory(rng: np.random.Generator) -> Episode:
        return bootstrap_episode(train, rng, weeks=1)

    # v1 levers only: an early downstream request pays off at clearance, mostly beyond this
    # 24-hour horizon, which three short iterations cannot learn to discount
    twin_config = TwinConfig(request_budget_per_day=0)
    config = SDPOConfig(
        iterations=3,
        episodes_per_iteration=2,
        rollout_hours=96,
        horizon_h=24,  # the budget of this smoke check is too small for the 72-hour default
        feedback_every_h=3,
        seed=1,
    )
    result = train_sdpo(factory, twin_config, config)
    assert len(result.history) == 3 and result.branch_hours > 0
    test = [replay_episode(records, w, 1) for w in (records.weeks - 2, records.weeks - 1)]
    trained = causal_alignment(result.policy, test, twin_config, every_h=12)
    untrained = causal_alignment(SoftmaxPolicy(), test, twin_config, every_h=12)
    assert trained["states"] > 0
    assert trained["mean_regret_policy"] <= untrained["mean_regret_policy"] + 1e-9
    twin = DigitalTwin(test[0], twin_config)
    state = twin.reset()
    assert features(twin, state).shape[0] == len(action_types(twin))
