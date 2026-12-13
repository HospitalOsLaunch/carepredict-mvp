"""Hybrid RL + SDPO (Self-Distillation Policy Optimization) on twin counterfactuals.

References: Hübotter et al., "Reinforcement Learning via Self-Distillation", arXiv:2601.20802
(SDPO); Liu et al., "Restoring the Sweet Spot: Pass-Rate Weighted Self-Distillation",
arXiv:2605.27765 (SC-SDPO). Adapted here to a linear softmax policy over hospital actions.

At a visited state s the student samples a group of G actions. The twin evaluates each one
against "no action" on cloned branches sharing every exogenous draw: the reward r_i is a
twin counterfactual advantage over `horizon_h` hours, and an attempt succeeds when
r_i >= success_margin.

- Continuation of the branches: after the evaluated first action, every branch follows the
  same continuation policy, so that r_i estimates Q^c(s, a_i) - Q^c(s, 0). The caller can
  supply the continuation as a policy factory (the preregistered bench uses the best tuned
  rule for every learned variant: a Bertsekas-style rollout whose targets are the rule's Q
  values, distilled into a policy that needs no twin). Otherwise `config.continuation`
  selects usual practice or the current greedy student.
- Effect prior: the action effects are hypotheses, not identified by the stay data. With a
  `config_sampler`, every training episode draws its own `TwinConfig` (from a stream derived
  from the seed) and uses it for its twin, its branches and its continuation.
- Privileged hints chi(a) (never shown to the student): the best successful sibling of the
  group ("correct solution" of the SDPO reprompt) and the counterfactual feedback of every
  evaluated attempt ("environment output"). With hint="full" the hint holds the
  counterfactual of every feasible action (stronger, costlier).
- Self-teacher: the same network, hint features switched on,
      logit_T(a) = theta_T[k(a)] . psi(s, a) + beta_T[k(a)] . chi(a),
  with one row of hint weights per action type (the no-action reference has no parameter
  block; its hint is zero by construction since it is the reference of every reward).
  theta_T and beta_T are exponential moving averages (regularized teacher, SDPO 2.3).
- Hint reading: beta maximizes the hinted policy's expected counterfactual reward on the
  evaluated actions, J(beta) = mean_s sum_a q_beta(a | s) r(s, a), q_beta being the teacher
  restricted to those actions. One ascent step per iteration, normalized per coordinate by
  the root mean square of the per-state gradients (`normalized_hint_step`): the step never
  exceeds `hint_learning_rate`, reaches it when the gradient has the same sign in every
  state, and shrinks like 1 / sqrt(states) when the hint's effect is noise. With
  `learn_hint_weights=False` beta stays at the prior (`professeur_fige` ablation).
- Student loss: lambda * GRPO(r_i - mean r) + (1 - lambda) * w(s) * D(student || sg(teacher)),
  D = reverse KL (SDPO eq. 1) or Jensen-Shannon; w(s) = 1, or [p(1-p)]^alpha normalized over
  states with 0 < p < 1 (SC-SDPO), p being the group pass rate. Rewards are advantages in
  patient-hours divided by one fixed scale (no per-group std normalization, as in the SDPO
  GRPO baseline); the GRPO term uses a PPO clipped ratio against the sampling policy because
  each batch is reused for several epochs.

Honest limitations of the adaptation: an LLM teacher reads its hint in context with abilities
learned in pre-training; here the hint enters through a small matrix beta. The feedback hint
is the reward itself and the solution hint marks the best evaluated attempt, so the gradient
of J is non-negative along the prior direction by construction: beta drifts towards a
sharper teacher at a rate bounded by the step size, and what the data decide is the
relative reading per action type and per hint. For the same reason `hint_gain` (teacher
minus student expected reward on the evaluated actions) is positive by construction: it is
a consistency check, not evidence of learning.

The distilled student amortizes counterfactual reasoning: it needs no twin at decision time.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .env import ACTION_TYPES, DigitalTwin, Policy, TwinConfig, TwinState, usual_practice
from .policy import SoftmaxPolicy, action_types, features, masked_softmax

EpisodeFactory = Callable[[np.random.Generator], Episode]
ContinuationFactory = Callable[[DigitalTwin], Policy]
ConfigSampler = Callable[[np.random.Generator], TwinConfig]
HINTS = ("solution_reussie", "retour_contrefactuel")
EFFECT_STREAM = 1  # spawn key of the effect-prior stream, independent of the episode stream


@dataclass(frozen=True)
class SDPOConfig:
    iterations: int = 12
    episodes_per_iteration: int = 4
    rollout_hours: int = 168
    feedback_every_h: int = 6
    horizon_h: int = 72
    group_size: int = 6
    success_margin: float = 1.0  # patient-hours of disorganisation avoided versus no action
    reward_scale: float = 4.0  # patient-hours per reward unit, fixed across states
    clip_ratio: float = 0.2
    hint: Literal["group", "full"] = "group"
    rl_weight: float = 0.5  # lambda: 0 = pure SDPO, 1 = pure GRPO
    divergence: Literal["reverse_kl", "jsd"] = "reverse_kl"
    pass_rate_alpha: float | None = None  # SC-SDPO weighting when set (paper default 0.5)
    teacher_ema: float = 0.3  # rate alpha of theta_T <- (1 - alpha) theta_T + alpha theta
    hint_prior: tuple[float, ...] = (2.0, 1.0)  # one weight per hint, shared by all types
    learn_hint_weights: bool = True  # False: beta fixed at the prior (professeur_fige)
    # Largest change of one hint weight per iteration (logit units per unit of hint). Over the
    # 12 preregistered iterations beta can move by up to 3, more than the prior itself, so the
    # data can double or cancel the prior reading; one iteration moves a hinted logit by at
    # most 0.25 per unit of hint (odds of the marked solution changed by at most 28 %).
    hint_learning_rate: float = 0.25
    learning_rate: float = 0.5
    epochs: int = 25
    l2: float = 1e-3
    continuation: Literal["usual", "student"] = "usual"  # unless a factory is supplied
    seed: int = 0


@dataclass
class Sample:
    psi: NDArray[np.float64]
    kinds: NDArray[np.int64]
    mask: NDArray[np.bool_]
    chi: NDArray[np.float64]  # privileged hint features, teacher only (actions x HINTS)
    known: NDArray[np.bool_]  # actions whose counterfactual reward is known
    reward: NDArray[np.float64]  # scaled counterfactual advantage (0 where unknown)
    group: NDArray[np.int64]  # sampled actions
    behavior: NDArray[np.float64]  # sampling distribution of the group (for the PPO ratio)
    pass_rate: float
    weight: float = 1.0
    teacher: NDArray[np.float64] = field(default_factory=lambda: np.zeros(0))


@dataclass
class TrainingResult:
    policy: SoftmaxPolicy
    hint_weights: NDArray[np.float64]  # action types x HINTS
    history: list[dict[str, float]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    branch_hours: int = 0


def hint_weight_matrix(beta: NDArray[np.float64], n_types: int) -> NDArray[np.float64]:
    """Hint weights with one row per action type; a 1-D beta is shared by every type."""
    weights = np.asarray(beta, dtype=np.float64)
    if weights.ndim == 1:
        return np.tile(weights, (n_types, 1))
    if weights.ndim != 2 or weights.shape[0] != n_types:
        raise ValueError(f"hint weights must have shape (n_hints,) or ({n_types}, n_hints)")
    return weights


def hint_logits(beta: NDArray[np.float64], sample: Sample, n_types: int) -> NDArray[np.float64]:
    """beta[k(a)] . chi(a) for every action, zero for the no-action reference."""
    weights = hint_weight_matrix(beta, n_types)
    if weights.shape[1] != sample.chi.shape[1]:
        raise ValueError("hint weights and hint features disagree on the number of hints")
    out = np.zeros(len(sample.kinds))
    active = sample.kinds >= 0
    out[active] = np.einsum("ah,ah->a", sample.chi[active], weights[sample.kinds[active]])
    return out


def teacher_logits(
    theta: NDArray[np.float64], beta: NDArray[np.float64], sample: Sample
) -> NDArray[np.float64]:
    """Self-teacher logits; beta has shape (n_hints,) or (n_action_types, n_hints)."""
    student = SoftmaxPolicy(theta).logits(sample.psi, sample.kinds)
    return student + hint_logits(beta, sample, theta.shape[0])


def _logit_grad(p: NDArray[np.float64], g: NDArray[np.float64]) -> NDArray[np.float64]:
    """Chain rule through a softmax: d/dl_b of sum_a f(p_a), with g_a = df/dp_a."""
    out: NDArray[np.float64] = p * (g - float(np.dot(p, g)))
    return out


def divergence_and_grad(
    p: NDArray[np.float64], q: NDArray[np.float64], mask: NDArray[np.bool_], kind: str
) -> tuple[float, NDArray[np.float64]]:
    """D(student p || teacher q) and its gradient with respect to the student logits."""
    eps = 1e-12
    lp, lq = np.log(np.where(mask, p, 1.0) + eps), np.log(np.where(mask, q, 1.0) + eps)
    if kind == "reverse_kl":
        value = float(np.sum(np.where(mask, p * (lp - lq), 0.0)))
        g = np.where(mask, lp - lq + 1.0, 0.0)
    elif kind == "jsd":
        m = 0.5 * (p + q)
        lm = np.log(np.where(mask, m, 1.0) + eps)
        value = 0.5 * float(np.sum(np.where(mask, p * (lp - lm) + q * (lq - lm), 0.0)))
        g = np.where(mask, 0.5 * (lp - lm), 0.0)
    else:
        raise ValueError(f"unknown divergence {kind}")
    return value, _logit_grad(p, g)


def student_loss_and_grad(
    theta: NDArray[np.float64], samples: list[Sample], config: SDPOConfig
) -> tuple[dict[str, float], NDArray[np.float64]]:
    policy = SoftmaxPolicy(theta)
    grad = np.zeros_like(theta)
    rl_total = sd_total = 0.0
    lam = config.rl_weight
    for s in samples:
        p = masked_softmax(policy.logits(s.psi, s.kinds), s.mask)
        dlogits = np.zeros_like(p)
        if lam > 0:
            rewards = s.reward[s.group]
            advantage = rewards - rewards.mean()  # GRPO without std normalization
            eps = config.clip_ratio
            for a, adv in zip(s.group, advantage, strict=True):
                ratio = p[a] / max(s.behavior[a], 1e-12)
                clipped = float(np.clip(ratio, 1 - eps, 1 + eps))
                rl_total -= min(ratio * adv, clipped * adv) / len(s.group)
                if (adv >= 0 and ratio <= 1 + eps) or (adv < 0 and ratio >= 1 - eps):
                    onehot = np.zeros_like(p)
                    onehot[a] = 1.0
                    dlogits -= lam * adv * ratio * (onehot - p) / len(s.group)
        if lam < 1 and s.weight > 0:
            value, g = divergence_and_grad(p, s.teacher, s.mask, config.divergence)
            sd_total += s.weight * value
            dlogits += (1 - lam) * s.weight * g
        active = s.kinds >= 0
        np.add.at(grad, s.kinds[active], dlogits[active, None] * s.psi[active])
    n = max(len(samples), 1)
    losses = {"rl": rl_total / n, "distillation": sd_total / n}
    losses["total"] = lam * losses["rl"] + (1 - lam) * losses["distillation"]
    losses["total"] += 0.5 * config.l2 * float(np.sum(theta**2))
    return losses, grad / n + config.l2 * theta


def known_value(logits: NDArray[np.float64], sample: Sample) -> float:
    """Expected scaled reward of a policy restricted to the actions the twin evaluated."""
    return float(np.dot(masked_softmax(logits, sample.known), sample.reward))


def hint_state_gradients(
    theta: NDArray[np.float64], beta: NDArray[np.float64], samples: list[Sample]
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Per state: expected scaled reward of the hinted teacher over the evaluated actions,
    and its gradient with respect to the per-type hint weights (states x types x hints)."""
    weights = hint_weight_matrix(beta, theta.shape[0])
    values = np.zeros(len(samples))
    grads = np.zeros((len(samples), *weights.shape))
    for i, s in enumerate(samples):
        q = masked_softmax(teacher_logits(theta, weights, s), s.known)
        values[i] = float(np.dot(q, s.reward))
        dlogits = q * (s.reward - values[i])  # d E_q[r] / d logit_a
        active = s.kinds >= 0
        np.add.at(grads[i], s.kinds[active], dlogits[active, None] * s.chi[active])
    return values, grads


def hint_gradient(
    theta: NDArray[np.float64], beta: NDArray[np.float64], samples: list[Sample]
) -> tuple[float, NDArray[np.float64]]:
    """J(beta), the hinted teacher's mean expected reward on the evaluated actions, and its
    gradient (same shape as beta: summed over types when beta is shared)."""
    values, grads = hint_state_gradients(theta, beta, samples)
    n = max(len(samples), 1)
    grad = grads.sum(axis=0) / n
    if np.asarray(beta).ndim == 1:
        grad = grad.sum(axis=0)
    return float(values.sum() / n), grad


def normalized_hint_step(grads: NDArray[np.float64], learning_rate: float) -> NDArray[np.float64]:
    """Ascent step on beta from per-state gradients (states x ...): learning_rate times the
    mean gradient over its root mean square, per coordinate.

    The ratio lies in [-1, 1] (Cauchy-Schwarz): the step reaches `learning_rate` when every
    state pushes the coordinate the same way and is about learning_rate / sqrt(states) when
    the per-state gradients are noise around zero; it is invariant to the scale of the hint
    and of the reward. This is Adam's normalization with the second moment estimated across
    the states of the batch instead of across the (few) iterations, and without momentum:
    Adam's first steps are about learning_rate * sign(gradient) whatever its reliability.
    Coordinates no state touches (an action type never evaluated) do not move."""
    if len(grads) == 0:
        return np.zeros(grads.shape[1:])
    mean = grads.mean(axis=0)
    rms = np.sqrt(np.mean(grads**2, axis=0))
    ratio = np.divide(mean, rms, out=np.zeros_like(mean), where=rms > 0)
    out: NDArray[np.float64] = learning_rate * ratio
    return out


def _branch_return(
    twin: DigitalTwin, state: TwinState, action: int, horizon_h: int, continuation: Policy
) -> float:
    branch = state.clone()
    return twin.step(branch, action) + twin.rollout(branch, continuation, horizon_h - 1)


def collect_sample(
    twin: DigitalTwin,
    state: TwinState,
    student: SoftmaxPolicy,
    rng: np.random.Generator,
    config: SDPOConfig,
    continuation: Policy,
) -> tuple[Sample, int]:
    """Group of attempts, their twin counterfactual rewards and the privileged hint."""
    mask = twin.mask(state)
    psi, kinds = features(twin, state), action_types(twin)
    p = masked_softmax(student.logits(psi, kinds), mask)
    group = rng.choice(twin.n_actions, size=config.group_size, p=p)
    queried = set(np.flatnonzero(mask)) if config.hint == "full" else {0, *group.tolist()}
    raw = np.zeros(twin.n_actions)
    for a in sorted(queried):
        raw[a] = _branch_return(twin, state, int(a), config.horizon_h, continuation)
    known = np.zeros(twin.n_actions, dtype=bool)
    known[sorted(queried)] = True
    advantage = np.where(known, raw - raw[0], 0.0)
    reward = advantage / config.reward_scale
    success = advantage[group] >= config.success_margin
    chi = np.zeros((twin.n_actions, len(HINTS)))
    if success.any():
        winners = group[success]
        chi[int(winners[np.argmax(advantage[winners])]), 0] = 1.0
    chi[:, 1] = reward
    sample = Sample(
        psi=psi,
        kinds=kinds,
        mask=mask,
        chi=chi,
        known=known,
        reward=reward,
        group=group.astype(np.int64),
        behavior=p,
        pass_rate=float(success.mean()),
    )
    return sample, len(queried) * config.horizon_h


def pass_rate_weights(samples: list[Sample], alpha: float) -> None:
    """SC-SDPO: w = [p(1-p)]^alpha, unit mean over states with 0 < p < 1, zero elsewhere."""
    raw = [(s.pass_rate * (1 - s.pass_rate)) ** alpha for s in samples]
    inside = [w for s, w in zip(samples, raw, strict=True) if 0 < s.pass_rate < 1]
    mean = float(np.mean(inside)) if inside else 1.0
    for s, w in zip(samples, raw, strict=True):
        s.weight = w / mean if 0 < s.pass_rate < 1 else 0.0


def effect_summary(configs: list[TwinConfig]) -> dict[str, float]:
    """Mean of every scalar `TwinConfig` field over the episodes (booleans as a share)."""
    summary: dict[str, float] = {}
    for item in fields(TwinConfig):
        values = [getattr(c, item.name) for c in configs]
        if values and all(isinstance(v, bool | int | float | np.number | np.bool_) for v in values):
            summary[f"effect_{item.name}"] = float(np.mean(values))
    return summary


def _validate(config: SDPOConfig) -> None:
    if not 0.0 <= config.rl_weight <= 1.0 or not 0.0 < config.teacher_ema <= 1.0:
        raise ValueError("rl_weight within [0, 1] and teacher_ema within (0, 1] required")
    if len(config.hint_prior) != len(HINTS):
        raise ValueError(f"hint_prior needs one weight per hint {HINTS}")
    if config.success_margin <= 0:
        raise ValueError("success_margin must be positive: no action is the reward reference")
    if config.hint_learning_rate < 0:
        raise ValueError("hint_learning_rate must be non-negative")


def train_sdpo(
    episode_factory: EpisodeFactory,
    twin_config: TwinConfig,
    config: SDPOConfig,
    log: Callable[[str], None] | None = None,
    *,
    continuation: ContinuationFactory | None = None,
    config_sampler: ConfigSampler | None = None,
) -> TrainingResult:
    """Train the student on twin counterfactuals.

    `continuation`, when given, overrides `config.continuation`: it is built once per
    training twin and followed by every counterfactual branch after its first action.
    `config_sampler`, when given, draws one `TwinConfig` per training episode (effect prior)
    used by that episode's twin, branches and continuation; `twin_config` is ignored then.
    Feedback states need the whole horizon inside the episode: with one-week episodes and no
    tail, a 72-hour horizon leaves the last 72 hours of the week without feedback, so
    training episodes should carry a tail of `horizon_h` hours after their decision end.
    Every history entry is deterministic given the seed except `wall_time_s`."""
    _validate(config)
    rng = np.random.default_rng(config.seed)
    effect_rng = np.random.default_rng(
        np.random.SeedSequence(config.seed, spawn_key=(EFFECT_STREAM,))
    )
    student = SoftmaxPolicy()
    n_types = student.theta.shape[0]
    theta_t = student.theta.copy()
    prior = hint_weight_matrix(np.asarray(config.hint_prior, dtype=np.float64), n_types)
    beta, beta_t = prior.copy(), prior.copy()
    result = TrainingResult(policy=student, hint_weights=beta.copy(), config=asdict(config))
    if continuation is not None:
        result.config["continuation"] = "supplied"
    result.config["effect_prior"] = config_sampler is not None
    for iteration in range(config.iterations):
        started = time.perf_counter()
        samples: list[Sample] = []
        on_policy: list[dict[str, float]] = []
        drawn: list[TwinConfig] = []
        for _ in range(config.episodes_per_iteration):
            episode = episode_factory(rng)
            episode_config = twin_config if config_sampler is None else config_sampler(effect_rng)
            drawn.append(episode_config)
            twin = DigitalTwin(episode, episode_config)
            state = twin.reset()
            actor = student.sampler(twin, rng)
            if continuation is not None:
                branch_policy = continuation(twin)
            elif config.continuation == "usual":
                branch_policy = usual_practice
            else:
                branch_policy = student.greedy(twin)
            start = state.t
            # the student acts in the decision window only; a tail (if any) is left to the
            # branches, which run usual practice there like every evaluated policy
            end = min(twin.episode.decision_end, start + config.rollout_hours)
            while state.t < end:
                due = (state.t - start) % config.feedback_every_h == 0
                # no feedback whose horizon would be cut by the episode end (biased to inaction)
                full = state.t + config.horizon_h <= twin.episode.hours
                if due and full and twin.mask(state).sum() > 1:
                    sample, cost = collect_sample(twin, state, student, rng, config, branch_policy)
                    samples.append(sample)
                    result.branch_hours += cost
                twin.step(state, actor(state))
            twin.check(state)
            on_policy.append(state.totals)
        if not samples:
            raise RuntimeError("no feedback state collected; lengthen rollouts or episodes")
        if config.pass_rate_alpha is not None:
            pass_rate_weights(samples, config.pass_rate_alpha)
        values, state_grads = hint_state_gradients(theta_t, beta, samples)
        hinted_value, beta_grad = float(values.mean()), state_grads.mean(axis=0)
        if config.learn_hint_weights:
            beta = beta + normalized_hint_step(state_grads, config.hint_learning_rate)
        for s in samples:
            s.teacher = masked_softmax(teacher_logits(theta_t, beta_t, s), s.mask)
        teacher_value = float(
            np.mean([known_value(teacher_logits(theta_t, beta_t, s), s) for s in samples])
        )
        student_value = float(
            np.mean([known_value(student.logits(s.psi, s.kinds), s) for s in samples])
        )
        theta = student.theta
        losses: dict[str, float] = {}
        for _ in range(config.epochs):
            losses, grad = student_loss_and_grad(theta, samples, config)
            theta = theta - config.learning_rate * grad
        student.theta = theta
        theta_t = (1 - config.teacher_ema) * theta_t + config.teacher_ema * theta
        if config.learn_hint_weights:  # skipped otherwise, so that beta_T is exactly the prior
            beta_t = (1 - config.teacher_ema) * beta_t + config.teacher_ema * beta
        result.hint_weights = beta.copy()
        greedy_reward = []
        for s in samples:
            choice = int(np.argmax(np.where(s.mask, student.logits(s.psi, s.kinds), -np.inf)))
            greedy_reward.append(float(s.reward[choice]) if s.known[choice] else np.nan)
        entry = {
            "iteration": float(iteration),
            "samples": float(len(samples)),
            "pass_rate": float(np.mean([s.pass_rate for s in samples])),
            "hinted_teacher_reward": hinted_value,
            "teacher_known_reward": teacher_value,
            "student_known_reward_before": student_value,
            # positive by construction: the hint contains the reward of the evaluated actions
            "hint_gain": teacher_value - student_value,
            "hint_grad_norm": float(np.linalg.norm(beta_grad)),
            "loss_rl": losses.get("rl", 0.0),
            "loss_distillation": losses.get("distillation", 0.0),
            "student_known_reward": float(np.nanmean(greedy_reward)),
            "on_policy_ed_wait_h": float(np.mean([t["ed_wait_h"] for t in on_policy])),
            "on_policy_reward": float(np.mean([t["reward"] for t in on_policy])),
            "branch_hours": float(result.branch_hours),
        }
        for k, kind in enumerate(ACTION_TYPES):
            for h, hint in enumerate(HINTS):
                entry[f"hint_weight_{kind}_{hint}"] = float(beta[k, h])
        if config_sampler is not None:
            entry.update(effect_summary(drawn))
        entry["wall_time_s"] = time.perf_counter() - started
        result.history.append(entry)
        if log:
            log(
                f"iteration {iteration + 1}/{config.iterations}: pass={entry['pass_rate']:.2f} "
                f"distil={entry['loss_distillation']:.3f} rl={entry['loss_rl']:.3f} "
                f"gain={entry['hint_gain']:+.3f} wait={entry['on_policy_ed_wait_h']:.1f} h "
                f"beta={np.round(beta, 2).tolist()} {entry['wall_time_s']:.1f} s"
            )
    return result
