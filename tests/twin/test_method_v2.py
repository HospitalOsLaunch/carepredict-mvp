"""Method of the v2 bench: rule continuation, effect prior, learned per-type hint reading."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import numpy as np
import pytest
from numpy.typing import NDArray

from hospitalos.twin.augment import Episode, bootstrap_episode, replay_episode
from hospitalos.twin.calibrate import RecordSet
from hospitalos.twin.env import ACTION_TYPES, DigitalTwin, Policy, TwinConfig, TwinState
from hospitalos.twin.policy import FEATURES, SoftmaxPolicy, hosting_rule
from hospitalos.twin.sdpo import (
    HINTS,
    Sample,
    SDPOConfig,
    TrainingResult,
    collect_sample,
    hint_gradient,
    hint_state_gradients,
    normalized_hint_step,
    pass_rate_weights,
    student_loss_and_grad,
    teacher_logits,
    train_sdpo,
)

N_TYPES, N_HINTS = len(ACTION_TYPES), len(HINTS)
SHORT = SDPOConfig(
    iterations=2,
    episodes_per_iteration=2,
    rollout_hours=48,
    horizon_h=12,
    feedback_every_h=6,
    epochs=5,
    seed=3,
)


def _factory(records: RecordSet) -> Callable[[np.random.Generator], Episode]:
    train = records.window(0, 168 * 6)

    def make(rng: np.random.Generator) -> Episode:
        return bootstrap_episode(train, rng, weeks=1)

    return make


def _twin_sample(records: RecordSet, config: SDPOConfig) -> Sample:
    twin = DigitalTwin(replay_episode(records, 3, 1), TwinConfig())
    state = twin.reset()
    while twin.mask(state).sum() < 4 or not state.queue:
        twin.step(state, 0)
    sample, _ = collect_sample(
        twin, state, SoftmaxPolicy(), np.random.default_rng(0), config, hosting_rule(1)(twin)
    )
    return sample


def _synthetic(rng: np.random.Generator, n: int, informative: bool) -> list[Sample]:
    """States with three units per action type and five evaluated attempts. Informative:
    the solution hint marks the best evaluated attempt when it beats no action; otherwise it
    marks a random evaluated attempt. The feedback hint is independent noise in both cases."""
    units = 3
    n_actions = 1 + N_TYPES * units
    kinds = np.array([-1] + [k for k in range(N_TYPES) for _ in range(units)], dtype=np.int64)
    samples = []
    for _ in range(n):
        psi = rng.normal(size=(n_actions, len(FEATURES)))
        psi[0] = 0.0
        known = np.zeros(n_actions, dtype=bool)
        tried = rng.choice(np.arange(1, n_actions), size=5, replace=False)
        known[0], known[tried] = True, True
        reward = np.where(known, rng.normal(size=n_actions), 0.0)
        reward[0] = 0.0
        chi = np.zeros((n_actions, N_HINTS))
        best = int(tried[np.argmax(reward[tried])])
        if informative and reward[best] > 0:
            chi[best, 0] = 1.0
        elif not informative:
            chi[int(rng.choice(tried)), 0] = 1.0
        chi[:, 1] = np.where(known, rng.normal(size=n_actions), 0.0)
        chi[0] = 0.0
        samples.append(
            Sample(
                psi=psi,
                kinds=kinds,
                mask=np.ones(n_actions, dtype=bool),
                chi=chi,
                known=known,
                reward=reward,
                group=tried.astype(np.int64),
                behavior=np.full(n_actions, 1.0 / n_actions),
                pass_rate=float(np.mean(reward[tried] >= 0.25)),
            )
        )
    return samples


def _learn(
    theta: NDArray[np.float64], informative: bool, seed: int
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Twelve iterations of the training update of beta, each on fresh states."""
    rng = np.random.default_rng(seed)
    prior = np.tile(np.asarray(SDPOConfig().hint_prior), (N_TYPES, 1))
    beta = prior.copy()
    for _ in range(12):
        _, grads = hint_state_gradients(theta, beta, _synthetic(rng, 100, informative))
        beta = beta + normalized_hint_step(grads, SDPOConfig().hint_learning_rate)
    return prior, beta


def test_preregistered_defaults() -> None:
    config = SDPOConfig()
    assert (config.horizon_h, config.feedback_every_h) == (72, 6)
    assert (config.iterations, config.episodes_per_iteration, config.group_size) == (12, 4, 6)
    assert config.rl_weight == 0.5 and config.learn_hint_weights


def test_hint_objective_gradient_matches_finite_differences(records: RecordSet) -> None:
    rng = np.random.default_rng(7)
    theta = rng.normal(scale=0.3, size=SoftmaxPolicy().theta.shape)
    beta = rng.normal(loc=1.0, scale=0.5, size=(N_TYPES, N_HINTS))
    samples = _synthetic(rng, 6, informative=True)
    samples.append(_twin_sample(records, SDPOConfig(group_size=8, hint="full")))
    value, grad = hint_gradient(theta, beta, samples)
    assert grad.shape == (N_TYPES, N_HINTS) and np.abs(grad).sum() > 0
    for index in np.ndindex(*beta.shape):
        bumped = beta.copy()
        bumped[index] += 1e-6
        up, _ = hint_gradient(theta, bumped, samples)
        bumped[index] -= 2e-6
        down, _ = hint_gradient(theta, bumped, samples)
        assert grad[index] == pytest.approx((up - down) / 2e-6, abs=1e-6)
    shared = np.array([2.0, 1.0])
    shared_value, shared_grad = hint_gradient(theta, shared, samples)
    tiled_value, tiled_grad = hint_gradient(theta, np.tile(shared, (N_TYPES, 1)), samples)
    assert shared_value == pytest.approx(tiled_value)
    assert np.allclose(shared_grad, tiled_grad.sum(axis=0))
    assert value == pytest.approx(float(np.mean(hint_state_gradients(theta, beta, samples)[0])))


@pytest.mark.parametrize("rl_weight", [0.0, 0.5, 1.0])
def test_student_gradient_with_a_per_type_teacher(records: RecordSet, rl_weight: float) -> None:
    config = SDPOConfig(group_size=8, rl_weight=rl_weight, pass_rate_alpha=0.5)
    rng = np.random.default_rng(11)
    samples = [_twin_sample(records, config), *_synthetic(rng, 3, informative=True)]
    beta = rng.normal(loc=1.5, size=(N_TYPES, N_HINTS))
    teacher_theta = rng.normal(scale=0.3, size=SoftmaxPolicy().theta.shape)
    pass_rate_weights(samples, 0.5)
    for s in samples:
        logits = teacher_logits(teacher_theta, beta, s)
        s.teacher = np.where(s.mask, np.exp(logits - logits[s.mask].max()), 0.0)
        s.teacher /= s.teacher.sum()
    theta = rng.normal(scale=0.3, size=SoftmaxPolicy().theta.shape)
    _, grad = student_loss_and_grad(theta, samples, config)
    for index in [(0, 0), (1, 3), (N_TYPES - 1, len(FEATURES) - 1)]:
        bumped = theta.copy()
        bumped[index] += 1e-6
        up, _ = student_loss_and_grad(bumped, samples, config)
        bumped[index] -= 2e-6
        down, _ = student_loss_and_grad(bumped, samples, config)
        assert grad[index] == pytest.approx((up["total"] - down["total"]) / 2e-6, abs=1e-5)


def test_normalized_step_is_bounded_and_scale_free() -> None:
    rng = np.random.default_rng(0)
    consistent = np.tile(rng.uniform(0.1, 1.0, size=(1, N_TYPES, N_HINTS)), (50, 1, 1))
    consistent[:, 0, 1] = 0.0  # a coordinate no state touches
    step = normalized_hint_step(consistent, 0.25)
    assert np.allclose(np.delete(step.ravel(), 1), 0.25) and step[0, 1] == 0.0
    noisy = rng.normal(size=(400, N_TYPES, N_HINTS))
    assert np.all(np.abs(normalized_hint_step(noisy, 0.25)) <= 0.25)
    assert np.abs(normalized_hint_step(noisy, 0.25)).mean() < 0.25 / 4
    assert np.allclose(normalized_hint_step(1e-6 * noisy, 0.25), normalized_hint_step(noisy, 0.25))


def test_informative_hint_moves_beta_and_raises_the_teacher_reward() -> None:
    theta = np.random.default_rng(1).normal(scale=0.2, size=SoftmaxPolicy().theta.shape)
    prior, learned = _learn(theta, informative=True, seed=2)
    _, noise = _learn(theta, informative=False, seed=2)
    moved = learned - prior
    assert np.all(moved[:, 0] > 1.0)  # the solution hint is read more strongly, for every type
    assert np.all(moved[:, 1] < -0.3)  # the noise feedback dilutes it: it is discounted
    assert np.all(np.abs(noise - prior) < 0.4)  # when no hint is informative, beta barely moves
    held_out = _synthetic(np.random.default_rng(3), 400, informative=True)
    before, _ = hint_gradient(theta, prior, held_out)
    after, _ = hint_gradient(theta, learned, held_out)
    assert after > before + 0.2  # measured 0.39 -> 0.84 reward units on fresh states


def test_teacher_logits_accept_shared_and_per_type_weights(records: RecordSet) -> None:
    sample = _twin_sample(records, SDPOConfig(group_size=8, hint="full"))
    theta = np.random.default_rng(4).normal(size=SoftmaxPolicy().theta.shape)
    shared = np.array([3.0, 1.0])
    assert np.allclose(
        teacher_logits(theta, shared, sample),
        teacher_logits(theta, np.tile(shared, (N_TYPES, 1)), sample),
    )
    per_type = np.arange(N_TYPES * N_HINTS, dtype=np.float64).reshape(N_TYPES, N_HINTS) + 1.0
    student = SoftmaxPolicy(theta).logits(sample.psi, sample.kinds)
    delta = teacher_logits(theta, per_type, sample) - student
    active = sample.kinds >= 0
    assert delta[0] == 0.0
    assert np.allclose(
        delta[active], np.sum(sample.chi[active] * per_type[sample.kinds[active]], 1)
    )
    with pytest.raises(ValueError):
        teacher_logits(theta, np.ones((N_TYPES + 1, N_HINTS)), sample)


def test_student_never_sees_the_hint(records: RecordSet) -> None:
    assert "chi" not in inspect.signature(SoftmaxPolicy.logits).parameters
    sample = _twin_sample(records, SDPOConfig(group_size=8))
    other = replace(sample, chi=np.random.default_rng(5).normal(size=sample.chi.shape))
    theta = np.random.default_rng(6).normal(size=SoftmaxPolicy().theta.shape)
    policy = SoftmaxPolicy(theta)
    assert np.array_equal(
        policy.logits(sample.psi, sample.kinds), policy.logits(other.psi, other.kinds)
    )
    grpo = SDPOConfig(rl_weight=1.0)  # without distillation the student loss ignores chi
    assert np.array_equal(
        student_loss_and_grad(theta, [sample], grpo)[1],
        student_loss_and_grad(theta, [other], grpo)[1],
    )
    beta = np.ones((N_TYPES, N_HINTS))
    assert not np.allclose(teacher_logits(theta, beta, sample), teacher_logits(theta, beta, other))


@dataclass
class Spy:
    """Records the twins a continuation is built for, its decisions and the sampled configs."""

    built: list[DigitalTwin] = field(default_factory=list)
    drawn: list[TwinConfig] = field(default_factory=list)
    hours: list[int] = field(default_factory=list)  # hour of every continuation decision

    @property
    def calls(self) -> int:
        return len(self.hours)

    def feedback_hours(self) -> list[int]:
        """Hour of the evaluated state of each branch: its decisions run t+1, t+2, ..."""
        return [t - 1 for i, t in enumerate(self.hours) if i == 0 or t != self.hours[i - 1] + 1]

    def continuation(self, twin: DigitalTwin) -> Policy:
        self.built.append(twin)
        rule = hosting_rule(1)(twin)

        def act(state: TwinState) -> int:
            self.hours.append(state.t)
            return rule(state)

        return act

    def sampler(self, rng: np.random.Generator) -> TwinConfig:
        config = replace(
            TwinConfig(),
            expedite_success=float(rng.uniform(0.3, 0.9)),
            expedite_hours=int(rng.integers(12, 37)),
            outlier_los_factor=float(rng.uniform(1.05, 1.4)),
        )
        self.drawn.append(config)
        return config


def _train(records: RecordSet, config: SDPOConfig) -> tuple[TrainingResult, Spy]:
    spy = Spy()
    result = train_sdpo(
        _factory(records),
        TwinConfig(),
        config,
        continuation=spy.continuation,
        config_sampler=spy.sampler,
    )
    return result, spy


def test_supplied_continuation_runs_every_branch_and_nothing_else(records: RecordSet) -> None:
    config = replace(SHORT, continuation="student")  # overridden by the supplied factory
    result, spy = _train(records, config)
    built, drawn = spy.built, spy.drawn
    episodes = config.iterations * config.episodes_per_iteration
    assert len(built) == len(drawn) == episodes
    assert all(twin.config is sampled for twin, sampled in zip(built, drawn, strict=True))
    # each branch: its first action, then horizon - 1 continuation decisions inside the episode
    h = config.horizon_h
    assert result.branch_hours > 0 and spy.calls == result.branch_hours // h * (h - 1)
    assert result.config["continuation"] == "supplied" and result.config["effect_prior"]
    for i, entry in enumerate(result.history):
        block = drawn[i * config.episodes_per_iteration : (i + 1) * config.episodes_per_iteration]
        assert entry["effect_expedite_success"] == pytest.approx(
            np.mean([c.expedite_success for c in block])
        )
        assert entry["effect_expedite_hours"] == pytest.approx(
            np.mean([c.expedite_hours for c in block])
        )
        assert entry["wall_time_s"] >= 0 and entry["hint_grad_norm"] >= 0


def test_same_seed_same_training_result(records: RecordSet) -> None:
    first, spy_first = _train(records, SHORT)
    second, spy_second = _train(records, SHORT)
    assert spy_first.drawn == spy_second.drawn
    assert np.array_equal(first.policy.theta, second.policy.theta)
    assert np.array_equal(first.hint_weights, second.hint_weights)
    assert first.branch_hours == second.branch_hours

    def stable(result: TrainingResult) -> list[dict[str, float]]:
        return [{k: v for k, v in h.items() if k != "wall_time_s"} for h in result.history]

    assert stable(first) == stable(second)
    other, spy_other = _train(records, replace(SHORT, seed=4))
    assert spy_other.drawn != spy_first.drawn
    assert not np.array_equal(other.policy.theta, first.policy.theta)


def test_frozen_teacher_keeps_the_prior_exactly(records: RecordSet) -> None:
    prior = np.tile(np.asarray(SHORT.hint_prior), (N_TYPES, 1))
    frozen, _ = _train(records, replace(SHORT, learn_hint_weights=False))
    assert frozen.hint_weights.shape == (N_TYPES, N_HINTS)
    assert np.array_equal(frozen.hint_weights, prior)
    keys = [f"hint_weight_{kind}_{hint}" for kind in ACTION_TYPES for hint in HINTS]
    for entry in frozen.history:
        assert [entry[k] for k in keys] == prior.ravel().tolist()
    learned, _ = _train(records, SHORT)
    assert not np.array_equal(learned.hint_weights, prior)
    assert learned.hint_weights.tolist() == [
        [learned.history[-1][f"hint_weight_{kind}_{hint}"] for hint in HINTS]
        for kind in ACTION_TYPES
    ]


def test_feedback_covers_the_whole_week_when_episodes_carry_a_tail(records: RecordSet) -> None:
    train = records.window(0, 168 * 6)
    week, horizon = 168, 72

    def with_tail(rng: np.random.Generator) -> Episode:  # warm-up, decision week, 168 h tail
        episode = bootstrap_episode(train, rng, weeks=2)
        return replace(episode, decision_end_h=episode.warmup_h + week)

    spy = Spy()
    config = replace(SHORT, iterations=1, rollout_hours=2 * week, horizon_h=horizon)
    result = train_sdpo(with_tail, TwinConfig(), config, continuation=spy.continuation)
    decision_end = 2 * week
    assert all(twin.episode.decision_end == decision_end for twin in spy.built)
    states = spy.feedback_hours()
    # late-week states get feedback (impossible without a tail: t + 72 > end of the week),
    # nothing is collected after the decision end, and the tail is left to usual practice
    assert max(states) > decision_end - horizon and max(states) < decision_end
    assert max(spy.hours) < decision_end
    # every collected state is one with visible branches: none was collected in the tail
    distinct = [t for i, t in enumerate(states) if i == 0 or t != states[i - 1]]
    assert len(distinct) == result.history[0]["samples"] > 0


def test_without_a_sampler_the_base_config_is_used(records: RecordSet) -> None:
    spy = Spy()
    base = replace(TwinConfig(), expedite_success=0.42)
    result = train_sdpo(
        _factory(records), base, replace(SHORT, iterations=1), continuation=spy.continuation
    )
    assert all(twin.config is base for twin in spy.built) and spy.calls > 0
    assert not any(key.startswith("effect_") for key in result.history[0])
    assert result.config["effect_prior"] is False
    with pytest.raises(ValueError):
        train_sdpo(_factory(records), base, replace(SHORT, hint_prior=(1.0,)))
