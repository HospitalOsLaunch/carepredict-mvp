"""Hybrid RL + SDPO (Self-Distillation Policy Optimization) on twin counterfactuals.

References: Hübotter et al., "Reinforcement Learning via Self-Distillation", arXiv:2601.20802
(SDPO); Liu et al., "Restoring the Sweet Spot: Pass-Rate Weighted Self-Distillation",
arXiv:2605.27765 (SC-SDPO). Adapted here to a linear softmax policy over hospital actions.

At a visited state s the student samples a group of G actions. The twin evaluates each one
against "no action" on cloned branches sharing every exogenous draw: the reward r_i is a
twin counterfactual advantage, and an attempt succeeds when r_i >= success_margin.

- Privileged hints (never shown to the student): the best successful sibling of the group
  ("correct solution" of the SDPO reprompt) and the counterfactual feedback of every
  evaluated attempt ("environment output"). With hint="full" the hint holds the
  counterfactual of every feasible action (stronger, costlier).
- Self-teacher: the same network, hint features switched on,
      logit_T(a) = theta_T[k(a)] . psi(s, a) + beta_T . chi(a, hint),
  where theta_T, beta_T are exponential moving averages (regularized teacher, SDPO 2.3).
  The hint weights beta are learned by RL on the hinted policy (privileged guidance towards
  the right counterfactual answer); the student has no hint input at all.
- Student loss: lambda * GRPO(r_i - mean r) + (1 - lambda) * w(s) * D(student || sg(teacher)),
  D = reverse KL (SDPO eq. 1) or Jensen-Shannon; w(s) = 1, or [p(1-p)]^alpha normalized over
  states with 0 < p < 1 (SC-SDPO), p being the group pass rate. Rewards are advantages in
  patient-hours divided by one fixed scale (no per-group std normalization, as in the SDPO
  GRPO baseline); the GRPO term uses a PPO clipped ratio against the sampling policy because
  each batch is reused for several epochs.

Honest limitation of the adaptation: an LLM teacher reads its hint in context with abilities
learned in pre-training; here the hint enters through two scalar weights beta, initialized
at `hint_prior` and adjusted by RL. The teacher is therefore close to a fixed-form tilt of
the reference policy by the hint. `hint_gain` (teacher minus student expected reward on the
evaluated actions) is logged to check that the teacher is actually better than the student.

The distilled student amortizes counterfactual reasoning: it needs no twin at decision time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

from .augment import Episode
from .env import DigitalTwin, Policy, TwinConfig, TwinState, usual_practice
from .policy import SoftmaxPolicy, action_types, features, masked_softmax

EpisodeFactory = Callable[[np.random.Generator], Episode]
HINTS = ("solution_reussie", "retour_contrefactuel")


@dataclass(frozen=True)
class SDPOConfig:
    iterations: int = 12
    episodes_per_iteration: int = 4
    rollout_hours: int = 168
    feedback_every_h: int = 3
    horizon_h: int = 24
    group_size: int = 6
    success_margin: float = 1.0  # patient-hours of disorganisation avoided versus no action
    reward_scale: float = 4.0  # patient-hours per reward unit, fixed across states
    clip_ratio: float = 0.2
    hint: Literal["group", "full"] = "group"
    rl_weight: float = 0.5  # lambda: 0 = pure SDPO, 1 = pure GRPO
    divergence: Literal["reverse_kl", "jsd"] = "reverse_kl"
    pass_rate_alpha: float | None = None  # SC-SDPO weighting when set (paper default 0.5)
    teacher_ema: float = 0.3  # rate alpha of theta_T <- (1 - alpha) theta_T + alpha theta
    hint_prior: tuple[float, float] = (2.0, 1.0)
    hint_learning_rate: float = 0.5
    learning_rate: float = 0.5
    epochs: int = 25
    l2: float = 1e-3
    continuation: Literal["usual", "student"] = "usual"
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
    hint_weights: NDArray[np.float64]
    history: list[dict[str, float]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    branch_hours: int = 0


def teacher_logits(
    theta: NDArray[np.float64], beta: NDArray[np.float64], sample: Sample
) -> NDArray[np.float64]:
    return SoftmaxPolicy(theta).logits(sample.psi, sample.kinds) + sample.chi @ beta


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


def hint_gradient(
    theta: NDArray[np.float64], beta: NDArray[np.float64], samples: list[Sample]
) -> tuple[float, NDArray[np.float64]]:
    """Expected scaled counterfactual reward of the hinted teacher over the known actions,
    and its gradient with respect to the hint weights (RL on the privileged policy)."""
    value, grad = 0.0, np.zeros_like(beta)
    for s in samples:
        q = masked_softmax(teacher_logits(theta, beta, s), s.known)
        expected = float(np.dot(q, s.reward))
        value += expected
        grad += (q * (s.reward - expected)) @ s.chi
    n = max(len(samples), 1)
    return value / n, grad / n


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


def train_sdpo(
    episode_factory: EpisodeFactory,
    twin_config: TwinConfig,
    config: SDPOConfig,
    log: Callable[[str], None] | None = None,
) -> TrainingResult:
    if not 0.0 <= config.rl_weight <= 1.0 or not 0.0 < config.teacher_ema <= 1.0:
        raise ValueError("rl_weight within [0, 1] and teacher_ema within (0, 1] required")
    rng = np.random.default_rng(config.seed)
    student = SoftmaxPolicy()
    theta_t = student.theta.copy()
    beta = np.asarray(config.hint_prior, dtype=np.float64)
    beta_t = beta.copy()
    result = TrainingResult(policy=student, hint_weights=beta, config=asdict(config))
    for iteration in range(config.iterations):
        samples: list[Sample] = []
        on_policy: list[dict[str, float]] = []
        for _ in range(config.episodes_per_iteration):
            twin = DigitalTwin(episode_factory(rng), twin_config)
            state = twin.reset()
            actor = student.sampler(twin, rng)
            continuation = (
                usual_practice if config.continuation == "usual" else student.greedy(twin)
            )
            start = state.t
            end = min(twin.episode.hours, start + config.rollout_hours)
            while state.t < end:
                due = (state.t - start) % config.feedback_every_h == 0
                # no feedback whose horizon would be cut by the episode end (biased to inaction)
                full = state.t + config.horizon_h <= twin.episode.hours
                if due and full and twin.mask(state).sum() > 1:
                    sample, cost = collect_sample(twin, state, student, rng, config, continuation)
                    samples.append(sample)
                    result.branch_hours += cost
                twin.step(state, actor(state))
            twin.check(state)
            on_policy.append(state.totals)
        if not samples:
            raise RuntimeError("no feedback state collected; lengthen rollouts or episodes")
        if config.pass_rate_alpha is not None:
            pass_rate_weights(samples, config.pass_rate_alpha)
        hinted_value, beta_grad = hint_gradient(theta_t, beta, samples)
        beta = beta + config.hint_learning_rate * beta_grad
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
        beta_t = (1 - config.teacher_ema) * beta_t + config.teacher_ema * beta
        result.hint_weights = beta.copy()
        greedy_reward = []
        for s in samples:
            choice = int(np.argmax(np.where(s.mask, student.logits(s.psi, s.kinds), -np.inf)))
            greedy_reward.append(float(s.reward[choice]) if s.known[choice] else np.nan)
        entry = {
            "iteration": float(iteration),
            "samples": float(len(samples)),
            "pass_rate": float(np.mean([s.pass_rate for s in samples])) if samples else 0.0,
            "hinted_teacher_reward": hinted_value,
            "teacher_known_reward": teacher_value,
            "student_known_reward_before": student_value,
            "hint_gain": teacher_value - student_value,
            "loss_rl": losses.get("rl", 0.0),
            "loss_distillation": losses.get("distillation", 0.0),
            "student_known_reward": float(np.nanmean(greedy_reward)) if samples else 0.0,
            "on_policy_ed_wait_h": float(np.mean([t["ed_wait_h"] for t in on_policy])),
            "on_policy_reward": float(np.mean([t["reward"] for t in on_policy])),
            "branch_hours": float(result.branch_hours),
            "hint_weight_solution": float(beta[0]),
            "hint_weight_feedback": float(beta[1]),
        }
        result.history.append(entry)
        if log:
            log(
                f"iteration {iteration + 1}/{config.iterations}: pass={entry['pass_rate']:.2f} "
                f"distil={entry['loss_distillation']:.3f} rl={entry['loss_rl']:.3f} "
                f"gain={entry['hint_gain']:+.3f} wait={entry['on_policy_ed_wait_h']:.1f} h "
                f"beta={np.round(beta, 2).tolist()}"
            )
    return result
