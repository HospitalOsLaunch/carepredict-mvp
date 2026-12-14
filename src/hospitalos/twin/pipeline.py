"""Strict temporal split, tuned rules, augmented hybrid RL + SDPO training, paired held-out
evaluation and the preregistered multi-site campaign (bench v2,
`docs/twin/PREREGISTRATION_BANC_V2.md`).

Protocol guarantees:
- training sees the export as it would have been extracted at the split time (`as_of`):
  no exit, decision or stay after the cutoff;
- test weeks are exact replays started from the observed census, followed by a 72-hour tail
  under usual practice that charges costs pushed past the decision window;
- every rule family of the registry is tuned on training episodes only (never a test week);
  the best tuned rule (`meilleure_regle`) is the comparator of every paired comparison;
- every paired block keeps per-episode values, so pooled analyses can be recomputed exactly;
- a fidelity gate flags the whole report as not interpretable when the twin does not
  reproduce the observed census and queue of the test weeks; a campaign excludes and lists
  such clusters.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import multiprocessing
import platform
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np

from .augment import (
    Episode,
    Perturbation,
    bootstrap_episode,
    parametric_episode,
    replay_episode,
    sample_perturbation,
    snapshot,
    stressed_replay,
)
from .calibrate import (
    RecordSet,
    as_of,
    calibrate,
    hosting_delay_quantiles,
    to_records,
    usual_hosting_delay,
)
from .contract import (
    DESTINATIONS,
    StayExport,
    load_export,
    require_pseudonymized,
    write_export,
)
from .demo_export import PROFILES, generate
from .env import ACTION_TYPES, DigitalTwin, Policy, TwinConfig, sample_effects, usual_practice
from .evaluate import (
    MISSPECIFICATIONS,
    applicable_overrides,
    causal_alignment,
    cluster_test,
    fidelity,
    holm,
    oracle,
    paired_evaluation,
    request_timing,
    sanitize,
    sensitivity,
)
from .policy import (
    combined_rule,
    expert_rule,
    hosting_and_downstream_rule,
    hosting_rule,
    request_rule,
)
from .pseudonymize import PseudonymizationPolicy, Pseudonymizer, load_key
from .sdpo import HINTS, SDPOConfig, TrainingResult, train_sdpo

PolicyFactory = Callable[[DigitalTwin], Policy]
RuleParams = Mapping[str, float]

MAIN = "hybride_rl_sdpo"
USUAL = "pratique_habituelle"
BEST_RULE = "meilleure_regle"
BASELINE = BEST_RULE  # comparator of every paired comparison
ORACLE = "oracle_deroulement"
VARIANTS: dict[str, dict[str, Any]] = {
    "grpo": {"rl_weight": 1.0},  # scalar counterfactual reward only
    "sdpo_pur": {"rl_weight": 0.0},
    "sc_sdpo": {"pass_rate_alpha": 0.5},
    "professeur_fige": {"learn_hint_weights": False},
    "indice_complet": {"hint": "full"},  # v1 ablation, not preregistered: opt-in only
}
PREREGISTERED_VARIANTS = ("grpo", "sdpo_pur", "sc_sdpo", "professeur_fige")
HOSTING_THRESHOLDS_H = (0, 1, 2, 3, 4, 6)
REQUEST_FRACTIONS = (0.25, 0.5, 0.75, 1.0)
PREREGISTERED_RULE_FAMILIES = (
    "regle_hebergement",
    "regle_hebergement_aval",
    "regle_demande_aval",
    "regle_combinee",
)
DISTILLED_LEARNED_BETA = (MAIN, "sdpo_pur", "sc_sdpo")  # distillation with learned beta
REQUEST_TIMING_POLICIES = (BEST_RULE, "regle_combinee", MAIN)  # review R1, M1 diagnostic
ROBUST_POLICIES = (USUAL, BEST_RULE, "grpo", MAIN)  # preregistration S5
WEIGHT_SENSITIVITY_POLICIES = (MAIN, "grpo")  # preregistration S4
TIE_BREAK = (
    "à récompense moyenne d'apprentissage égale : la famille enregistrée la première, puis, "
    "dans la famille, le dernier point de la grille (le plus proche de la pratique habituelle)"
)


@dataclass(frozen=True)
class PipelineConfig:
    test_weeks: int = 4
    tail_h: int = 72
    parametric_share: float = 0.3
    variants: tuple[str, ...] = PREREGISTERED_VARIANTS
    oracle_episodes: int = 2
    tuning_episodes: int = 8
    thresholds: tuple[int, ...] = HOSTING_THRESHOLDS_H
    request_fractions: tuple[float, ...] = REQUEST_FRACTIONS
    outlier_weight_grid: tuple[float, ...] = ()  # S4; the campaign uses (2.0, 6.0, 12.0)
    fidelity_max_relative_mae: float = 0.15
    fidelity_queue_ratio: tuple[float, float] = (0.67, 1.5)
    seed: int = 0


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- random streams -------------------------------------------------------------------------
STREAM_REPLAY, STREAM_STRESS, STREAM_TUNING, STREAM_CLUSTER = 1, 2, 3, 4


def derive_seed(*keys: int) -> int:
    """63-bit seed of one stream from non-negative integer keys (purpose, seed, week...)
    through numpy's `SeedSequence`: distinct keys give independent streams. Replaces
    `seed + offset`, under which week w + 1 of one seed reused the draws of week w of the
    next seed, and the three profiles of a seed shared every stream (review R1, minor 3)."""
    state = np.random.SeedSequence(list(keys)).generate_state(1, dtype=np.uint64)
    return int(state[0]) >> 1


def cluster_seed(profile: str, seed: int) -> int:
    """Seed of the tuning, replay, training and effect-prior streams of one campaign cluster;
    the synthetic export itself keeps `seed` (profile A unchanged)."""
    return derive_seed(STREAM_CLUSTER, seed, int.from_bytes(profile.encode(), "big"))


# -- data -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Prepared:
    """Strict temporal split of one pseudonymized export."""

    export: StayExport
    records: RecordSet
    train: RecordSet
    split: int  # first test week; training sees weeks [0, split) as of the cutoff
    twin_config: TwinConfig
    test_weeks: tuple[int, ...]
    test_episodes: tuple[Episode, ...]


def prepare(
    pseudo_dir: Path, pipeline: PipelineConfig, twin_config: TwinConfig | None = None
) -> Prepared:
    export = load_export(pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv")
    require_pseudonymized(export)
    records = to_records(export)
    # decision test weeks [split, W-1); week W-1 only supplies the tail
    split = records.weeks - 1 - pipeline.test_weeks
    if split < records.burn_in_weeks + 3 or pipeline.tail_h > 168:
        raise ValueError("not enough complete weeks for burn-in, training, test and tail")
    cutoff = records.origin + dt.timedelta(hours=168 * split)
    train = to_records(as_of(export, cutoff), burn_in_weeks=records.burn_in_weeks)
    if train.origin != records.origin or train.weeks != split:
        raise RuntimeError("training records are not aligned with the full timeline")
    config = twin_config or TwinConfig()
    hosting = usual_hosting_delay(train)
    if hosting is not None:
        config = replace(config, outlier_after_h=hosting)
    # bench v2 item 3: per-patient hosting delay drawn from the training distribution
    config = replace(config, hosting_delay_quantiles=hosting_delay_quantiles(train))
    weeks = tuple(range(split, records.weeks - 1))
    # rule medians from training data only (stays completed before the split)
    episodes = tuple(
        replay_episode(
            records,
            w,
            1,
            tail_h=pipeline.tail_h,
            seed=derive_seed(STREAM_REPLAY, pipeline.seed, w),
            median_cutoff_h=168 * split,
        )
        for w in weeks
    )
    return Prepared(export, records, train, split, config, weeks, episodes)


def _fidelity_rows(prepared: Prepared, config: TwinConfig) -> list[dict[str, Any]]:
    return [
        {"week": w, **fidelity(prepared.records, 168 * w, ep, config)}
        for w, ep in zip(prepared.test_weeks, prepared.test_episodes, strict=True)
    ]


def _fidelity_summary(rows: Sequence[Mapping[str, Any]]) -> tuple[float, float | None]:
    mae = float(np.mean([r["census_relative_mae"] for r in rows]))
    queue_twin = sum(r["twin_queue_h"] for r in rows)
    queue_observed = sum(r["observed_queue_h"] for r in rows)
    return mae, (queue_twin / queue_observed if queue_observed else None)


def fidelity_gate(prepared: Prepared, pipeline: PipelineConfig) -> dict[str, Any]:
    """Usual-practice replay of the test weeks against the observed census and queue.

    Also reports the bench v1 usual practice (every patient hosted after the median delay)
    on the same weeks: bench v2 item 3 claims that per-patient delays correct the v1
    underestimation of the wait, which only this comparison can check (review R1, minor
    1). The gate itself uses the v2 twin only."""
    rows = _fidelity_rows(prepared, prepared.twin_config)
    mae, ratio = _fidelity_summary(rows)
    low, high = pipeline.fidelity_queue_ratio
    ok = mae <= pipeline.fidelity_max_relative_mae and (ratio is not None and low <= ratio <= high)
    v1_mae, v1_ratio = _fidelity_summary(
        _fidelity_rows(prepared, replace(prepared.twin_config, hosting_delay_quantiles=()))
    )
    return {
        "relative_census_mae": mae,
        "queue_ratio_twin_over_observed": ratio,
        "pass": ok,
        "weeks": rows,
        "v1_median_rule": {
            "relative_census_mae": v1_mae,
            "queue_ratio_twin_over_observed": v1_ratio,
        },
    }


def episode_factory(
    train: RecordSet, share: float, last_week: int, tail_h: int = 72
) -> Callable[[np.random.Generator], Episode]:
    """Augmented training episodes from training records only, each started from an
    observed census: week-block bootstrap or aggregate generation, then perturbed.

    Each episode is one warm-up week, one decision week and a `tail_h` tail under usual
    practice, like the test weeks: without the tail, counterfactual feedback with a 72-hour
    horizon could never be collected on Friday to Sunday (declared fix, integration)."""
    calibration = calibrate(train)

    def with_tail(episode: Episode) -> Episode:
        end = episode.warmup_h + 168 + tail_h
        return replace(
            episode,
            arrivals=episode.arrivals[:end],
            capacity=episode.capacity[:, :end],
            decision_end_h=episode.warmup_h + 168,
        )

    def make(rng: np.random.Generator) -> Episode:
        perturbation = sample_perturbation(rng, len(train.units), 168)
        if rng.random() < share:
            week = int(rng.integers(train.burn_in_weeks, last_week))
            initial = snapshot(train, 168 * week, rng, perturbation.aval_scale)
            return with_tail(
                parametric_episode(
                    calibration, rng, weeks=2, perturbation=perturbation, initial=initial
                )
            )
        return with_tail(
            bootstrap_episode(train, rng, weeks=2, perturbation=perturbation, last_week=last_week)
        )

    return make


def stress_scenarios() -> tuple[Perturbation, Perturbation]:
    aval = tuple(1.6 if name in ("smr", "ehpad", "had") else 1.0 for name in DESTINATIONS)
    return (
        Perturbation(family="crise_aval", aval_scale=aval),
        Perturbation(family="epidemie", surge=(0, 168, 1.3)),
    )


# -- rule registry --------------------------------------------------------------------------
@dataclass(frozen=True)
class RuleFamily:
    """A simple rule family: `build(params)` gives the policy of one grid point."""

    name: str
    build: Callable[[RuleParams], PolicyFactory]
    grid: tuple[RuleParams, ...]


def parameter_grid(**axes: Sequence[float]) -> tuple[dict[str, float], ...]:
    """Cartesian product of named axes, in declaration order (last axis varies fastest)."""
    names = tuple(axes)
    return tuple(
        dict(zip(names, values, strict=True)) for values in itertools.product(*axes.values())
    )


def rule_families(
    thresholds: Sequence[int] = HOSTING_THRESHOLDS_H,
    fractions: Sequence[float] = REQUEST_FRACTIONS,
) -> tuple[RuleFamily, ...]:
    """Registry of the preregistered rule families with their grids (registration order is
    the first tie-break of the best rule)."""
    families = [
        RuleFamily(
            "regle_hebergement",
            lambda p: hosting_rule(int(p["threshold_h"])),
            parameter_grid(threshold_h=thresholds),
        ),
        RuleFamily(
            "regle_hebergement_aval",
            lambda p: hosting_and_downstream_rule(int(p["threshold_h"])),
            parameter_grid(threshold_h=thresholds),
        ),
        RuleFamily(
            "regle_demande_aval",
            lambda p: request_rule(p["fraction"]),
            parameter_grid(fraction=fractions),
        ),
        RuleFamily(
            "regle_combinee",
            lambda p: combined_rule(int(p["threshold_h"]), p["fraction"]),
            parameter_grid(threshold_h=thresholds, fraction=fractions),
        ),
    ]
    return tuple(families)


@dataclass(frozen=True)
class TunedRules:
    best_family: str
    best_params: dict[str, float]
    best_training_reward: float
    policies: dict[str, PolicyFactory]  # tuned grid point of every family
    families: dict[str, dict[str, Any]] = field(default_factory=dict)
    ties: tuple[dict[str, Any], ...] = ()  # other grid points tied with the best rule

    @property
    def best_policy(self) -> PolicyFactory:
        return self.policies[self.best_family]

    def summary(self) -> dict[str, Any]:
        return {
            "best": {
                "family": self.best_family,
                "params": dict(self.best_params),
                "training_reward": self.best_training_reward,
                "tied_with": [dict(t) for t in self.ties],
            },
            "families": self.families,
            "tie_break": TIE_BREAK,
        }


def _tied(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def episode_reward(episode: Episode, policy: PolicyFactory, config: TwinConfig) -> float:
    twin = DigitalTwin(episode, config)
    state = twin.reset()
    twin.rollout(state, policy(twin))
    return float(state.totals["reward"])


def tune_rules(
    families: Sequence[RuleFamily], episodes: Sequence[Episode], config: TwinConfig
) -> TunedRules:
    """Mean reward of every grid point of every family on the given (training) episodes.

    Best rule: argmax of the mean training reward over all families and grid points, ties
    broken deterministically by `TIE_BREAK` (earlier family, then later grid point). Ties
    are reported (`tied_best_points` per family, `ties` of the best rule): a tied axis is
    not binding on the tuning episodes (review R1, minor 2). The caller must pass training
    episodes only: this function never sees a test week."""
    if not families or not episodes:
        raise ValueError("at least one rule family and one tuning episode are required")
    candidates: list[tuple[float, int, int]] = []
    summary: dict[str, dict[str, Any]] = {}
    policies: dict[str, PolicyFactory] = {}
    for fi, family in enumerate(families):
        if family.name in summary or not family.grid:
            raise ValueError(f"duplicate or empty rule family {family.name!r}")
        rewards = [
            float(np.mean([episode_reward(ep, family.build(params), config) for ep in episodes]))
            for params in family.grid
        ]
        gi = max(range(len(rewards)), key=lambda i: (rewards[i], i))
        policies[family.name] = family.build(family.grid[gi])
        summary[family.name] = {
            "best_params": dict(family.grid[gi]),
            "best_training_reward": rewards[gi],
            "tied_best_points": sum(_tied(r, rewards[gi]) for r in rewards),
            "grid": [
                {"params": dict(params), "training_reward": reward}
                for params, reward in zip(family.grid, rewards, strict=True)
            ],
        }
        candidates += [(reward, -fi, i) for i, reward in enumerate(rewards)]
    reward, neg_fi, gi = max(candidates)
    best = families[-neg_fi]
    ties = tuple(
        {"family": families[-f].name, "params": dict(families[-f].grid[i])}
        for r, f, i in candidates
        if (f, i) != (neg_fi, gi) and _tied(r, reward)
    )
    return TunedRules(
        best_family=best.name,
        best_params=dict(best.grid[gi]),
        best_training_reward=reward,
        policies=policies,
        families=summary,
        ties=ties,
    )


def make_tuning_episodes(
    factory: Callable[[np.random.Generator], Episode], count: int, seed: int
) -> list[Episode]:
    """Training-only episodes on which every rule is tuned (common to all families)."""
    rng = np.random.default_rng(seed)
    return [factory(rng) for _ in range(count)]


# -- learned policies -----------------------------------------------------------------------
def protocol_training_arguments(
    continuation: PolicyFactory, twin_config: TwinConfig
) -> dict[str, Any]:
    """Extra `train_sdpo` arguments of the bench v2 protocol (preregistration): branches
    continued by the best tuned rule, and training under the declared effect prior around
    `twin_config` (the base configuration, or the S4 configuration of another weight)."""
    # The report records the wiring under "training_protocol" (the campaign flags it).
    return {
        "continuation": continuation,
        "config_sampler": lambda rng: sample_effects(rng, twin_config),
    }


def training_protocol(
    trained: Mapping[str, TrainingResult], continuation: str = BEST_RULE
) -> dict[str, Any]:
    """What the learned methods were actually trained with, read back from each training
    result (not rebuilt from a fresh call, which could never disagree; review R1, minor 5):
    `continuation` names the factory the caller supplied."""
    variants: dict[str, dict[str, Any]] = {}
    for name, result in trained.items():
        supplied = result.config.get("continuation") == "supplied"
        variants[name] = {
            "continuation": continuation if supplied else str(result.config.get("continuation")),
            "effect_prior": bool(result.config.get("effect_prior")),
        }
    used = sorted({str(v["continuation"]) for v in variants.values()})
    return {
        "continuation": used[0] if len(used) == 1 else "mixte",
        "effect_prior": bool(variants) and all(v["effect_prior"] for v in variants.values()),
        "variants": variants,
    }


def train_variants(
    names: Sequence[str],
    factory: Callable[[np.random.Generator], Episode],
    twin_config: TwinConfig,
    sdpo: SDPOConfig,
    continuation: PolicyFactory,
    log: Callable[[str], None],
) -> tuple[dict[str, TrainingResult], dict[str, list[str]]]:
    """Train the main hybrid (if listed) and its variants; a variant whose overrides are not
    all SDPOConfig fields is skipped and reported, never silently dropped."""
    applicable, skipped = applicable_overrides(
        {name: VARIANTS.get(name, {}) for name in names}, SDPOConfig
    )
    arguments = protocol_training_arguments(continuation, twin_config)
    trained: dict[str, TrainingResult] = {}
    for name, overrides in applicable.items():
        log(f"training {name}")
        trained[name] = train_sdpo(
            factory, twin_config, replace(sdpo, **overrides), log=log, **arguments
        )
    for name, unknown in skipped.items():
        log(f"variant {name} skipped: unknown SDPOConfig fields {unknown}")
    return trained, skipped


# -- run ------------------------------------------------------------------------------------
def outlier_weight_sensitivity(
    weights: Sequence[float],
    prepared: Prepared,
    factory: Callable[[np.random.Generator], Episode],
    tuning: Sequence[Episode],
    families: Sequence[RuleFamily],
    sdpo: SDPOConfig,
    tuned: TunedRules,
    trained: Mapping[str, TrainingResult],
    log: Callable[[str], None],
) -> dict[str, Any]:
    """Preregistration S4: for each hosting weight, rules re-tuned and the hybrid and GRPO
    re-trained under that weight, then evaluated on the test weeks under the same weight.
    At the base weight the main run is reused (identical by construction: same seeds)."""
    base = prepared.twin_config.w_outlier
    out: dict[str, Any] = {}
    for weight in weights:
        config = replace(prepared.twin_config, w_outlier=weight)
        reuse = weight == base
        tuned_w = tuned if reuse else tune_rules(families, tuning, config)
        models = {n: trained[n] for n in WEIGHT_SENSITIVITY_POLICIES if reuse and n in trained}
        missing = [n for n in WEIGHT_SENSITIVITY_POLICIES if n not in models]
        if missing:
            log(f"S4 hosting weight {weight:g}: training {', '.join(missing)}")
            extra, _ = train_variants(
                missing, factory, config, sdpo, tuned_w.best_policy, lambda _msg: None
            )
            models.update(extra)
        policies: dict[str, PolicyFactory] = {
            USUAL: lambda twin: usual_practice,
            BEST_RULE: tuned_w.best_policy,
            **{name: result.policy.greedy for name, result in models.items()},
        }
        out[f"{weight:g}"] = {
            "w_outlier": weight,
            "rules_retuned": not reuse,
            "trained_for_this_weight": missing,
            "best_rule": tuned_w.summary()["best"],
            "evaluation": paired_evaluation(
                list(prepared.test_episodes), policies, config, baseline=BEST_RULE
            ),
        }
    return {"base_weight": base, "weights": list(weights), "by_weight": out}


def run(
    pseudo_dir: Path,
    output: Path,
    sdpo: SDPOConfig,
    pipeline: PipelineConfig,
    twin_config: TwinConfig | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    unknown = set(pipeline.variants) - set(VARIANTS)
    if unknown:
        raise ValueError(f"unknown variants: {sorted(unknown)}")
    stays, capacity = pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv"
    prepared = prepare(pseudo_dir, pipeline, twin_config)
    records, train, split = prepared.records, prepared.train, prepared.split
    config = prepared.twin_config
    test_episodes = list(prepared.test_episodes)
    output.mkdir(parents=True, exist_ok=True)
    calibrate(train).save(output / "calibration.json")
    log(
        f"{len(records.records)} stays ({prepared.export.censored} in progress at extraction), "
        f"{records.weeks} weeks: burn-in {records.burn_in_weeks}, train up to week {split}, "
        f"test weeks {split}-{records.weeks - 2}, tail {pipeline.tail_h} h"
    )
    gate = fidelity_gate(prepared, pipeline)
    ratio = gate["queue_ratio_twin_over_observed"]
    log(
        f"fidelity: census relative MAE {gate['relative_census_mae']:.1%}, queue-hours "
        f"twin/observed {'n/a' if ratio is None else f'{ratio:.2f}'} -> "
        f"{'PASS' if gate['pass'] else 'FAIL'}"
    )

    factory = episode_factory(
        train, pipeline.parametric_share, last_week=split - 1, tail_h=pipeline.tail_h
    )
    families = rule_families(pipeline.thresholds, pipeline.request_fractions)
    tuning_seed = derive_seed(STREAM_TUNING, pipeline.seed)
    tuning = make_tuning_episodes(factory, pipeline.tuning_episodes, tuning_seed)
    tuned = tune_rules(families, tuning, config)
    for name, entry in tuned.families.items():
        log(f"{name}: {entry['best_params']} tuned on training episodes")
    log(f"best rule: {tuned.best_family} {tuned.best_params}")

    trained, skipped_variants = train_variants(
        (MAIN, *pipeline.variants), factory, config, sdpo, tuned.best_policy, log
    )
    if MAIN not in trained:
        raise RuntimeError("the main hybrid could not be trained")
    trained[MAIN].policy.save(output / "policy.json")

    policies: dict[str, PolicyFactory] = {
        USUAL: lambda twin: usual_practice,
        BEST_RULE: tuned.best_policy,
        **{name: result.policy.greedy for name, result in trained.items()},
        **tuned.policies,
        "regle_aval": expert_rule,  # untuned v1 reference, outside the best-rule selection
    }

    log("paired evaluation on held-out real weeks (with tail)")
    held_out = paired_evaluation(test_episodes, policies, config, baseline=BEST_RULE)
    scenarios = stress_scenarios()
    stress_episodes = [
        stressed_replay(
            records,
            w,
            1,
            scenarios[i % 2],
            tail_h=pipeline.tail_h,
            seed=derive_seed(STREAM_STRESS, pipeline.seed, w),
            median_cutoff_h=168 * prepared.split,
        )
        for i, w in enumerate(prepared.test_weeks)
    ]
    stressed = paired_evaluation(stress_episodes, policies, config, baseline=BEST_RULE)
    robust = {name: policies[name] for name in ROBUST_POLICIES if name in policies}
    applied, skipped_misspecifications = applicable_overrides(MISSPECIFICATIONS, TwinConfig)
    log(
        "robustness to misspecified twin hypotheses"
        + (f" (skipped: {sorted(skipped_misspecifications)})" if skipped_misspecifications else "")
    )
    misspecified = sensitivity(test_episodes, robust, config, applied, baseline=BEST_RULE)
    oracle_summary = None
    if pipeline.oracle_episodes:
        log("rollout oracle on the best rule, on a subset of test weeks")
        oracle_summary = paired_evaluation(
            test_episodes[: pipeline.oracle_episodes],
            {
                USUAL: policies[USUAL],
                BEST_RULE: policies[BEST_RULE],
                MAIN: policies[MAIN],
                ORACLE: oracle(sdpo.horizon_h, base=tuned.best_policy),
            },
            config,
            baseline=BEST_RULE,
        )
    log("timing of the delayed downstream-request lever (review R1, M1)")
    timing = {
        name: request_timing(test_episodes, policies[name], config, sdpo.horizon_h)
        for name in REQUEST_TIMING_POLICIES
        if name in policies
    }
    alignment = {
        name: causal_alignment(
            result.policy,
            test_episodes,
            config,
            horizon_h=sdpo.horizon_h,
            continuation=tuned.best_policy,
        )
        for name, result in trained.items()
    }
    weight_sensitivity = None
    if pipeline.outlier_weight_grid:
        log(f"S4 hosting-weight sensitivity {list(pipeline.outlier_weight_grid)}")
        weight_sensitivity = outlier_weight_sensitivity(
            pipeline.outlier_weight_grid,
            prepared,
            factory,
            tuning,
            families,
            sdpo,
            tuned,
            trained,
            log,
        )
    registered = {family.name for family in families}
    report = {
        "schema": "HOSPITALOS_TWIN_REPORT_4",
        "status": "PROTOTYPE_UNVALIDATED",
        "interpretable": gate["pass"],
        "claim_scope": (
            "contrefactuels du jumeau sous ses hypothèses structurelles ; aucun effet causal "
            "identifié sur un hôpital réel"
        ),
        "protocol": {
            "preregistration": "docs/twin/PREREGISTRATION_BANC_V2.md",
            "baseline": BEST_RULE,
            "main": MAIN,
            "reward": "fenêtre de décision plus queue en pratique habituelle",
        },
        "runtime": {"python": platform.python_version(), "numpy": np.__version__},
        "inputs_sha256": {"sejours.csv": _digest(stays), "capacite.csv": _digest(capacity)},
        "split": {
            "burn_in_weeks": records.burn_in_weeks,
            "train_weeks": split,
            "test_weeks": pipeline.test_weeks,
            "tail_h": pipeline.tail_h,
            "unit_count": len(records.units),
            "stays_in_progress_at_extraction": prepared.export.censored,
            "training_stays_censored_at_cutoff": sum(r.censored for r in train.records),
        },
        "twin_config": asdict(config),
        "sdpo_config": asdict(sdpo),
        "variants": {name: VARIANTS.get(name, {}) for name in trained},
        "skipped_variants": skipped_variants,
        "training_protocol": training_protocol(trained),
        "pipeline_config": asdict(pipeline),
        "fidelity": gate,
        "rules": {
            **tuned.summary(),
            "tuning_episodes": {
                "count": len(tuning),
                "seed": tuning_seed,
                "labels": [episode.label for episode in tuning],
            },
            "unregistered_preregistered_families": [
                name for name in PREREGISTERED_RULE_FAMILIES if name not in registered
            ],
        },
        "training": {
            name: {
                "history": result.history,
                "branch_hours": result.branch_hours,
                "hint_weights": np.asarray(result.hint_weights).tolist(),
                "config": result.config,
            }
            for name, result in trained.items()
        },
        "held_out_real_weeks": held_out,
        "held_out_stressed_weeks": stressed,
        "misspecification": misspecified,
        "skipped_misspecifications": skipped_misspecifications,
        "oracle_subset": oracle_summary,
        "request_timing": timing,
        "causal_alignment": alignment,
        "outlier_weight_sensitivity": weight_sensitivity,
    }
    clean: dict[str, Any] = sanitize(report)
    (output / "report.json").write_text(json.dumps(clean, indent=1, allow_nan=False) + "\n")
    (output / "report.md").write_text(render(clean))
    return clean


# -- report ---------------------------------------------------------------------------------
def _fmt(entry: dict[str, Any], against: str = "reference") -> str:
    if against == "baseline":
        mean, (low, high) = entry["delta_vs_baseline"], entry["delta_vs_baseline_ci95"]
    else:
        mean, (low, high) = entry["delta_vs_reference"], entry["delta_ci95"]
    if low is None:
        return f"{mean:+.1f}"
    return f"{mean:+.1f} [{low:+.1f} ; {high:+.1f}]"


def _optional(value: float | None, pattern: str) -> str:
    return "—" if value is None else pattern.format(value)


def _params(params: Mapping[str, Any]) -> str:
    return ", ".join(f"{k} = {v:g}" for k, v in params.items())


def _policy_table(block: dict[str, Any], metrics: tuple[str, ...]) -> list[str]:
    lines = []
    for name, entry in block["policies"].items():
        if name != block["reference"]:
            cells = [_fmt(entry[m]) for m in metrics]
            if block.get("baseline"):
                cells.append(
                    "—" if name == block["baseline"] else _fmt(entry["reward"], "baseline")
                )
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return lines


def _v1_fidelity_line(fid: Mapping[str, Any]) -> list[str]:
    v1 = fid.get("v1_median_rule")
    if not v1:
        return []
    return [
        "",
        "Même rejeu avec la pratique habituelle du banc v1 (hébergement après le délai médian) : "
        f"erreur relative du recensement {v1['relative_census_mae']:.1%}, heures d'attente "
        f"jumeau / observées {_optional(v1['queue_ratio_twin_over_observed'], '{:.2f}')} "
        "(item 3 du banc v2 : les délais tirés par patient devaient corriger la "
        "sous-estimation de l'attente).",
    ]


def render(report: dict[str, Any]) -> str:
    split, fid = report["split"], report["fidelity"]
    verdict = "PASSE" if fid["pass"] else "ÉCHEC — résultats non interprétables"
    lines = [
        "# Jumeau numérique — hybride RL + SDPO : rapport d'évaluation hors ligne",
        "",
        f"Statut : `{report['status']}` · interprétable : `{report['interpretable']}`. "
        f"Portée : {report['claim_scope']}.",
        "",
        f"Découpage temporel strict : {split['burn_in_weeks']} semaines de préchauffage des "
        f"données, apprentissage sur les semaines {split['burn_in_weeks']}–"
        f"{split['train_weeks'] - 1} vues à la date de coupure, {split['test_weeks']} semaines "
        f"de test rejouées depuis le recensement observé, puis {split['tail_h']} h en pratique "
        "habituelle. Séjours en cours à l'extraction : "
        f"{split['stays_in_progress_at_extraction']}.",
        "",
        f"## Fidélité du jumeau : {verdict}",
        "",
        f"Erreur relative du recensement {fid['relative_census_mae']:.1%} ; heures d'attente "
        f"jumeau / observées {_optional(fid['queue_ratio_twin_over_observed'], '{:.2f}')}.",
        *_v1_fidelity_line(fid),
        "",
        "| Semaine | MAE recensement (patients/unité-heure) | Erreur relative "
        "| Attente observée (patient-h) | Attente jumeau (patient-h) |",
        "|---|---|---|---|---|",
    ]
    for row in fid["weeks"]:
        lines.append(
            f"| {row['week']} | {row['census_mae_per_unit_hour']:.2f} | "
            f"{row['census_relative_mae']:.1%} | {row['observed_queue_h']:.0f} | "
            f"{row['twin_queue_h']:.0f} |"
        )
    rules = report["rules"]
    best = rules["best"]
    lines += [
        "",
        "## Règles réglées sur les épisodes d'apprentissage "
        f"({rules['tuning_episodes']['count']} épisodes, jamais le test)",
        "",
        "| Famille | Meilleur point de grille | Récompense moyenne d'apprentissage "
        "| Points ex aequo |",
        "|---|---|---|---|",
    ]
    for name, entry in rules["families"].items():
        lines.append(
            f"| {name} | {_params(entry['best_params'])} | {entry['best_training_reward']:+.1f} "
            f"| {entry.get('tied_best_points', '—')} / {len(entry['grid'])} |"
        )
    lines += [
        "",
        f"Meilleure règle (`{BEST_RULE}`, comparateur de toutes les comparaisons appariées) : "
        f"{best['family']} ({_params(best['params'])}). Départage : {rules['tie_break']}.",
    ]
    if best.get("tied_with"):
        lines.append(
            f"Ex aequo sur les épisodes de réglage ({len(best['tied_with'])}) : "
            + "; ".join(f"{t['family']} ({_params(t['params'])})" for t in best["tied_with"])
            + ". La valeur retenue vient du départage ; h = 0 et h = 1 sont la même politique "
            "(tout patient en file à la décision a attendu au moins 1 h)."
        )
    if rules["unregistered_preregistered_families"]:
        lines.append(
            "Familles préenregistrées absentes de ce banc : "
            + ", ".join(rules["unregistered_preregistered_families"])
            + "."
        )
    protocol = report["training_protocol"]
    lines += [
        "",
        f"Continuation des branches contrefactuelles à l'entraînement : "
        f"`{protocol['continuation']}` ; a priori sur les effets : "
        f"{'oui' if protocol['effect_prior'] else 'non'}.",
    ]
    if report["skipped_variants"]:
        lines.append(
            "Variantes non disponibles dans ce banc (ignorées) : "
            + ", ".join(f"{k} ({', '.join(v)})" for k, v in report["skipped_variants"].items())
            + "."
        )
    metrics = ("ed_wait_h", "outliers", "cancellations", "surge_bed_h", "aval_bed_h", "reward")
    for title, key in (
        ("Semaines de test réelles rejouées", "held_out_real_weeks"),
        ("Semaines de test sous stress (augmentation)", "held_out_stressed_weeks"),
        (
            "Sous-ensemble avec l'oracle de déroulement sur la meilleure règle (clairvoyant : "
            "branches sur le futur réalisé de la semaine de test)",
            "oracle_subset",
        ),
    ):
        block = report.get(key)
        if block:
            extra = f" | Récompense vs {block['baseline']}" if block.get("baseline") else ""
            header = [
                "| Politique | Attente lit (patient-h) | Hébergements | Déprogrammations "
                f"| Lits supp. (lit-h) | Aval (lit-h) | Récompense{extra} |",
                "|---" * (7 + bool(extra)) + "|",
            ]
            lines += [
                "",
                f"## {title} — écarts appariés contre la pratique habituelle "
                f"({block['episodes']} épisodes, IC 95 % de Student)",
                "",
                *header,
                *_policy_table(block, metrics),
            ]
    lines += [
        "",
        "## Robustesse à un jumeau mal spécifié (politiques figées, semaines de test)",
        "",
        "| Hypothèse alternative | Politique | Attente lit (patient-h) | Hébergements "
        f"| Récompense | Récompense vs {BEST_RULE} |",
        "|---|---|---|---|---|---|",
    ]
    for scenario, block in report["misspecification"].items():
        for name, entry in block["policies"].items():
            if name != block["reference"]:
                cells = " | ".join(_fmt(entry[m]) for m in ("ed_wait_h", "outliers", "reward"))
                versus = "—" if name == block.get("baseline") else _fmt(entry["reward"], "baseline")
                lines.append(f"| {scenario} | {name} | {cells} | {versus} |")
    if report["skipped_misspecifications"]:
        lines.append("")
        lines.append(
            "Hypothèses non applicables à ce jumeau (champs absents de `TwinConfig`) : "
            + ", ".join(
                f"{k} ({', '.join(v)})" for k, v in report["skipped_misspecifications"].items()
            )
            + "."
        )
    weights = report.get("outlier_weight_sensitivity")
    if weights:
        lines += [
            "",
            "## Sensibilité au poids de l'hébergement (règles re-réglées, hybride et GRPO "
            "ré-entraînés)",
            "",
            f"| Poids | Meilleure règle | Politique | Récompense vs {BEST_RULE} |",
            "|---|---|---|---|",
        ]
        for key, entry in weights["by_weight"].items():
            rule = f"{entry['best_rule']['family']} ({_params(entry['best_rule']['params'])})"
            for name, values in entry["evaluation"]["policies"].items():
                if name in WEIGHT_SENSITIVITY_POLICIES:
                    lines.append(
                        f"| {key} | {rule} | {name} | {_fmt(values['reward'], 'baseline')} |"
                    )
    timing = report.get("request_timing")
    if timing:
        lines += [
            "",
            "## Levier différé `demander_aval` : ce que voient l'évaluation et l'horizon",
            "",
            "Lits-heures libérés par les demandes anticipées efficaces (entre la nouvelle sortie "
            "et la sortie en pratique habituelle), semaines de test. Les demandes sur besoin "
            "vrai encore en attente à la fin de l'épisode coûtent sans bénéfice compté.",
            "",
            "| Politique | Demandes | Efficaces | En attente à la fin | Lits-h libérés "
            "| Dans l'épisode | Dans l'horizon | Sortie au-delà de l'horizon "
            "| Médiane demande → sortie (h) |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, entry in timing.items():
            lines.append(
                f"| {name} | {entry['requests']} | {entry['effective_requests']} | "
                f"{entry['pending_true_need_at_end']} | {entry['freed_bed_h']:.0f} | "
                f"{_optional(entry['share_freed_within_episode'], '{:.0%}')} | "
                f"{_optional(entry['share_freed_within_horizon'], '{:.0%}')} | "
                f"{_optional(entry['share_new_exit_beyond_horizon'], '{:.0%}')} | "
                f"{_optional(entry['median_request_to_new_exit_h'], '{:.0f}')} |"
            )
        horizon = next(iter(timing.values()))["horizon_h"]
        lines.append("")
        lines.append(f"Horizon contrefactuel de l'entraînement : {horizon} h.")
    lines += [
        "",
        "## Alignement contrefactuel (états de test visités en pratique habituelle)",
        "",
        "Les variantes distillées sont entraînées à imiter cette cible : un meilleur score "
        "montre qu'elles généralisent leur cible, pas que leurs décisions sont meilleures.",
        "",
        "| Politique | États | Spearman logits/contrefactuel | Top-1 | Regret moyen "
        "| Regret « ne rien faire » | Gain moyen du professeur | Heures de branches |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, block in report["causal_alignment"].items():
        history = report["training"][name]["history"]
        gain = float(np.mean([h["hint_gain"] for h in history])) if history else None
        lines.append(
            f"| {name} | {block['states']} | "
            f"{_optional(block['spearman_logits_vs_counterfactual'], '{:.2f}')} | "
            f"{_optional(block['top1_agreement'], '{:.0%}')} | "
            f"{_optional(block['mean_regret_policy'], '{:.2f}')} | "
            f"{_optional(block['mean_regret_no_action'], '{:.2f}')} | "
            f"{_optional(gain, '{:+.3f}')} | "
            f"{report['training'][name]['branch_hours']} |"
        )
    lines += [
        "",
        "Les effets des actions (accélération d'aval, lit supplémentaire, hébergement) sont des "
        "hypothèses du jumeau (`twin_config`), non identifiées par les données de séjour.",
        "",
    ]
    return "\n".join(lines)


# -- demo chain and campaign ----------------------------------------------------------------
def demo_chain(
    work: Path,
    sdpo: SDPOConfig,
    pipeline: PipelineConfig,
    weeks: int = 16,
    seed: int = 0,
    profile: str = "A",
    key: bytes | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Whole chain on the synthetic stand-in: generate, pseudonymize under a throwaway key
    (random unless given), then train and evaluate. Results do not depend on the key."""
    if work.exists() and any(work.iterdir()):
        raise FileExistsError(work)
    raw, pseudo = work / "brut_enclave", work / "pseudonymise"
    log(json.dumps(generate(raw, weeks=weeks, seed=seed, profile=profile)))
    key_file = work / "enclave_cle.bin"
    key_file.write_bytes(secrets.token_hex(32).encode() if key is None else key)
    key_file.chmod(0o600)
    export = load_export(raw / "sejours.csv", raw / "capacite.csv")
    result, report = Pseudonymizer(
        load_key(key_file), f"site-demo-{profile}", PseudonymizationPolicy()
    ).apply(export)
    write_export(result, pseudo)
    (pseudo / "pseudonymisation.json").write_text(json.dumps(report, indent=1) + "\n")
    return run(pseudo, work / "resultats", sdpo, pipeline, log=log)


@dataclass(frozen=True)
class CampaignConfig:
    profiles: tuple[str, ...] = ("A", "B", "C")
    seeds: tuple[int, ...] = (0, 1, 2)
    weeks: int = 30
    jobs: int = 4


# Frozen snapshot of the preregistered plan (review R1, minor 5): every value a run records
# is compared to it, so that any override (CLI, code default, variant table) is declared.
FROZEN_CAMPAIGN: dict[str, Any] = {"profiles": ("A", "B", "C"), "seeds": (0, 1, 2), "weeks": 30}
FROZEN_PIPELINE: dict[str, Any] = {
    "test_weeks": 11,
    "tail_h": 72,
    "parametric_share": 0.3,
    "oracle_episodes": 2,
    "tuning_episodes": 8,
    "thresholds": HOSTING_THRESHOLDS_H,
    "request_fractions": REQUEST_FRACTIONS,
    "outlier_weight_grid": (2.0, 6.0, 12.0),
    "fidelity_max_relative_mae": 0.15,
    "fidelity_queue_ratio": (0.67, 1.5),
}
FROZEN_SDPO: dict[str, Any] = {
    "iterations": 12,
    "episodes_per_iteration": 4,
    "rollout_hours": 168,
    "feedback_every_h": 6,
    "horizon_h": 72,
    "group_size": 6,
    "success_margin": 1.0,
    "reward_scale": 4.0,
    "clip_ratio": 0.2,
    "hint": "group",
    "rl_weight": 0.5,
    "divergence": "reverse_kl",
    "pass_rate_alpha": None,
    "teacher_ema": 0.3,
    "hint_prior": (2.0, 1.0),
    "learn_hint_weights": True,
    "hint_learning_rate": 0.25,
    "learning_rate": 0.5,
    "epochs": 25,
    "l2": 1e-3,
}
FROZEN_TWIN: dict[str, Any] = {  # base values; outlier_after_h and the quantiles are fitted
    "outlier_los_factor": 1.15,
    "expedite_hours": 24,
    "expedite_success": 0.6,
    "expedite_budget_per_day": 4,
    "surge_max": 2,
    "surge_duration_h": 24,
    "w_wait": 1.0,
    "w_outlier": 2.0,
    "w_cancel": 4.0,
    "w_surge_h": 0.4,
    "w_expedite": 0.5,
    "request_budget_per_day": 4,
    "orientation_accuracy": 0.8,
    "offer_held": False,
    "w_request": 0.5,
}
FROZEN_VARIANTS: dict[str, dict[str, Any]] = {
    "grpo": {"rl_weight": 1.0},
    "sdpo_pur": {"rl_weight": 0.0},
    "sc_sdpo": {"pass_rate_alpha": 0.5},
    "professeur_fige": {"learn_hint_weights": False},
}
PREREGISTERED_CAMPAIGN: dict[str, Any] = {**FROZEN_CAMPAIGN, **FROZEN_PIPELINE, **FROZEN_SDPO}
PRIMARY_CRITERION = """\
Δ = récompense(hybride RL + SDPO) − récompense(meilleure règle), apparié par semaine de test
(fenêtre plus queue de 72 h), poids de base, configuration de base.

- Unité statistique : la moyenne de Δ par grappe ; estimation = moyenne sur les grappes.
- Intervalle : IC 95 % de Student sur les grappes (8 ddl si les 9 grappes sont retenues).
- **Succès si la borne basse est > 0.** Sinon : « pas de preuve que l'hybride bat la meilleure
  règle ».
- Exclusion : une grappe dont la porte de fidélité échoue (recensement ≤ 15 %, heures de file dans
  [0,67 ; 1,5]) est exclue et déclarée."""
SECONDARY = (
    ("S1", MAIN, "grpo", "hybride − GRPO (apport propre de la distillation)"),
    ("S2_sdpo_pur", "sdpo_pur", BEST_RULE, "SDPO pur − meilleure règle"),
    ("S2_sc_sdpo", "sc_sdpo", BEST_RULE, "SC-SDPO − meilleure règle"),
    ("S2_grpo", "grpo", BEST_RULE, "GRPO − meilleure règle"),
    ("S2_professeur_fige", "professeur_fige", BEST_RULE, "professeur figé − meilleure règle"),
    (
        "S3",
        MAIN,
        "professeur_fige",
        "hybride − professeur figé (β croissant par construction − β figé ; pas une lecture "
        "des indices apprise des données)",
    ),
)
DECLARED_CHOICES = (
    "Meilleure règle : " + TIE_BREAK + ". La règle aval experte non réglée (`regle_aval`) reste "
    "une référence descriptive hors sélection.",
    "Δ par grappe : moyenne, sur les semaines de test, des écarts appariés recalculés à partir "
    "des valeurs par épisode du rapport (récompense de la fenêtre plus la queue de 72 h).",
    "Critères secondaires : test de Student bilatéral sur les moyennes par grappe, Holm à "
    "α = 0,05 sur les comparaisons S1–S3 disponibles ; un p indéfini (variance nulle) compte "
    "comme p = 1.",
    "S4 : au poids de base (2), l'exécution principale est réutilisée au lieu d'être "
    "ré-entraînée (résultat identique par construction : mêmes graines, mêmes épisodes).",
    "S5 : hypothèse appliquée seulement si tous ses champs existent dans `TwinConfig` ; les "
    "autres sont listées comme non applicables.",
    "Profils : B = 0,7 × lits, arrivées × 0,62, aval × 1,5 ; C = 1,4 × lits, urgences × 1,36, "
    "programmé × 1,5 en volume. Facteurs d'arrivée choisis pour une occupation proche de A "
    "(≈ 87 % mesurés sur les 30 semaines des graines 0–2, semaines de test comprises ; "
    "occupation seulement, aucune information de résultat).",
    "Graines : l'export de substitution d'une grappe utilise sa graine (0, 1 ou 2) ; les flux "
    "de réglage, de rejeu (par semaine), de stress, d'entraînement et de l'a priori sur les "
    "effets sont dérivés par `SeedSequence` de (usage, graine, profil, semaine), donc "
    "indépendants entre grappes et entre semaines. Correction de la revue R1 (mineur 3) : "
    "l'exécution 1 partageait ces flux entre les profils d'une même graine et décalait les "
    "semaines d'une graine sur la suivante.",
    "Destination d'un séjour en cours à la coupure (ou à l'extraction) : inconnue à cette "
    "date, donc exclue des parts calibrées et tirée des parts des séjours terminés de son "
    "unité. Correction de la revue R1 (mineur 4) : l'exécution 1 utilisait, pour une centaine "
    "de patients des épisodes d'apprentissage, la destination réalisée après la coupure.",
    "Une grappe en erreur d'exécution arrête la campagne : aucune exclusion hors porte de "
    "fidélité.",
    "Épisodes d'apprentissage : une semaine de préchauffage, une semaine de décision et une "
    "queue de 72 h en pratique habituelle (comme le test). Défaut corrigé à l'intégration, avant "
    "toute exécution : sans queue, l'horizon de 72 h empêchait tout retour contrefactuel du "
    "vendredi au dimanche.",
    "Banc v2 : une offre d'aval qui arrive à l'heure même de la décision médicale compte comme "
    "arrivée avant (perdue si `offer_held` est faux) ; les budgets quotidiens sont rechargés à "
    "chaque heure t ≡ 0 (mod 24), état initial compris.",
    "Délai d'hébergement : quantiles 2,5–97,5 % des attentes observées des patients hébergés "
    "(apprentissage, k ≥ 5), arrondis à l'heure. Médianes de durée clinique par unité demandée, "
    "calculées sur les séjours terminés avant la coupure ; un patient hébergé est comparé à la "
    "médiane de l'unité qui l'accueille.",
    "Méthode : l'a priori sur les effets est tiré sur un flux aléatoire séparé dérivé de la "
    "graine (mêmes effets tirés pour toutes les variantes) ; pas d'Adam pour β mais un pas "
    "normalisé par itération (moyenne / moyenne quadratique des gradients par état). "
    "Changements de méthode depuis la v1, non préenregistrés (revue R1, mineur 6) : β est une "
    "matrice 4 × 2 (un poids par type d'action et par indice) au lieu d'un vecteur de 2 "
    "partagé, et le pas vaut 0,25 au lieu de 0,5.",
    "β croissant par construction (revue R1, M2) : le gradient de J sur l'indice « solution » "
    "vaut q_w (r_w − V) ≥ 0, car r_w est la meilleure des récompenses évaluées, et la somme "
    "sur les types du gradient sur l'indice « retour » vaut Var_q(r) ≥ 0. S3 oppose donc un "
    "professeur qui s'affûte selon un calendrier fixe à un professeur figé ; il ne mesure pas "
    "une lecture des indices apprise des données (part des pas de β ≥ 0 rapportée ci-dessus). "
    "S2_professeur_fige compare le professeur figé à la meilleure règle. J est dérivé en "
    "(θ_T, β), la distillation utilise (θ_T, β_T). Correctif possible, hors de cette "
    "campagne : évaluer J sur une moitié du groupe et construire l'indice sur l'autre.",
    "Limite (revue R1, M1) : l'horizon contrefactuel de 72 h et la queue de 72 h, "
    "préenregistrés, ne voient qu'une petite partie de l'effet du levier différé "
    "`demander_aval` (diagnostic `request_timing` ci-dessus). Mesuré en revue sur "
    "l'exécution 1 (A0, B0, C0, `regle_combinee`) : 4 à 13 % des lits-heures libérés par une "
    "demande efficace tombent dans les 72 h qui suivent la demande, 39 à 52 % dans l'épisode "
    "évalué, et 30 à 35 demandes sur besoin vrai par grappe restent en attente à la fin. Les "
    "cibles apprises (Q de la règle sur 72 h) sont presque aveugles à ce levier, alors que les "
    "règles sont réglées sur un retour qui en voit environ la moitié : la comparaison "
    "principale est biaisée contre les méthodes apprises sur ce levier, et un ÉCHEC ne dit "
    "pas que l'anticipation est sans valeur. Exécution exploratoire déclarée à part "
    "(horizon et queue de 168 h).",
    "Grille `regle_demande_aval(f)` peu contraignante (revue R1, mineur 2) : avec 4 demandes "
    "par jour, le budget est épuisé chaque nuit pour presque tout f ; les ex aequo de réglage "
    "sont signalés, et la valeur de f retenue vient alors du départage.",
    "Item 3 du banc v2 : la fidélité de la pratique habituelle du banc v1 (délai médian) est "
    "rapportée à côté de celle du banc v2, sur les mêmes semaines (revue R1, mineur 1) ; la "
    "porte n'utilise que le banc v2.",
    "Oracle de déroulement : clairvoyant, ses branches jouent le futur réalisé de la semaine "
    "de test (revue R1, mineur 7). C'est la valeur d'une anticipation parfaite sur l'horizon, "
    "pas une politique atteignable.",
    "Écarts au plan : les paramètres de campagne, de `PipelineConfig`, de `SDPOConfig`, les "
    "valeurs de base de `TwinConfig` et les surcharges des variantes enregistrés dans chaque "
    "rapport sont comparés à un instantané figé ; la continuation et l'a priori sont relus "
    "dans les résultats d'entraînement (revue R1, mineur 5). Limite (revue R2, mineur 6) : "
    "toute continuation fournie est étiquetée `meilleure_regle`, et la configuration de chaque "
    "entraînement (S4 compris) n'est pas comparée au plan dans le code ; vérifiée en revue R2 : "
    "0 écart sur 45 entraînements.",
    "Destination tirée aussi dans les rejeux de test (revue R2, mineur 1, non corrigé) : la "
    "règle « destination inconnue pour un séjour en cours » s'applique aux séjours en cours à "
    "l'extraction des semaines de test, qui ne sont donc plus rejouées à l'identique, et le "
    "tirage n'est pas conditionné à l'observable (besoin d'aval vrai de 51–56 % chez les "
    "séjours censurés, contre 25–28 % dans les parts tirées). Mesuré en revue R2 : 22 à 70 "
    "destinations changent par grappe ; Δ principal −9,6 avec les destinations enregistrées "
    "contre −10,4 ; verdict inchangé. Non relancé : la boucle de revue s'est arrêtée (aucun "
    "défaut critique ni majeur au tour 2), et une correction choisie après lecture des "
    "résultats, qui favoriserait l'hybride, ne remplace pas le résultat préenregistré.",
    "Part du levier différé dans l'écart (revue R2, mineur 2) : en masquant les demandes de "
    "l'hybride, Δ passe de −10,4 à −8,3 [−17,7 ; +1,1] ; environ 2 points viennent du levier, "
    "le reste de l'hébergement et de l'accélération d'aval. L'hybride s'en sert selon des "
    "logits proches de zéro (0 à 308 demandes par grappe) ; la meilleure règle ne demande "
    "que dans une grappe sur 9.",
)


def cluster_name(profile: str, seed: int) -> str:
    return f"{profile}_graine{seed}"


ClusterJob = tuple[Path, str, int, int, SDPOConfig, PipelineConfig]


def _cluster_job(job: ClusterJob) -> dict[str, Any]:
    """One (profile, seed) cluster in its own directory; the log goes to run.log."""
    work, profile, seed, weeks, sdpo, pipeline = job
    work.mkdir(parents=True, exist_ok=False)
    start = time.perf_counter()
    with (work / "run.log").open("w", encoding="utf-8") as handle:

        def log(message: str) -> None:
            handle.write(message + "\n")
            handle.flush()

        demo_chain(
            work / "chaine", sdpo, pipeline, weeks=weeks, seed=seed, profile=profile, log=log
        )
    return {
        "cluster": cluster_name(profile, seed),
        "profile": profile,
        "seed": seed,
        "elapsed_s": round(time.perf_counter() - start, 1),
        "raw_export_sha256": _digest(work / "chaine" / "brut_enclave" / "sejours.csv"),
        "report_path": str(work / "chaine" / "resultats" / "report.json"),
    }


def run_campaign(
    workdir: Path,
    campaign: CampaignConfig,
    sdpo: SDPOConfig,
    pipeline: PipelineConfig,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Preregistered campaign: every (profile, seed) cluster runs the whole demo chain in a
    separate process (at most `jobs` at once), then clusters are pooled (`pool_campaign`)."""
    if workdir.exists() and any(workdir.iterdir()):
        raise FileExistsError(workdir)
    unknown = sorted(set(campaign.profiles) - set(PROFILES))
    if unknown or not campaign.profiles or not campaign.seeds:
        raise ValueError(f"profiles within {sorted(PROFILES)} and seeds required ({unknown})")
    if len(set(campaign.profiles)) != len(campaign.profiles) or len(set(campaign.seeds)) != len(
        campaign.seeds
    ):
        raise ValueError("duplicate profile or seed")
    workdir.mkdir(parents=True, exist_ok=True)
    jobs: list[ClusterJob] = [
        (
            workdir / cluster_name(profile, seed),
            profile,
            seed,
            campaign.weeks,
            replace(sdpo, seed=cluster_seed(profile, seed)),
            replace(pipeline, seed=cluster_seed(profile, seed)),
        )
        for profile in campaign.profiles
        for seed in campaign.seeds
    ]
    log(f"campaign: {len(jobs)} clusters, at most {campaign.jobs} in parallel")
    done: dict[str, dict[str, Any]] = {}

    def record(meta: dict[str, Any]) -> None:
        done[meta["cluster"]] = meta
        log(f"cluster {meta['cluster']} done in {meta['elapsed_s']:.0f} s")

    if campaign.jobs <= 1 or len(jobs) == 1:
        for job in jobs:
            record(_cluster_job(job))
    else:
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(min(campaign.jobs, len(jobs)), mp_context=context) as pool:
            futures = [pool.submit(_cluster_job, job) for job in jobs]
            for future in as_completed(futures):
                record(future.result())
    clusters = []
    for _, profile, seed, *_rest in jobs:
        meta = done[cluster_name(profile, seed)]
        report = json.loads(Path(meta.pop("report_path")).read_text())
        clusters.append({**meta, "report": report})
    summary = pool_campaign(clusters, campaign, sdpo, pipeline)
    (workdir / "campaign.json").write_text(json.dumps(summary, indent=1, allow_nan=False) + "\n")
    (workdir / "campaign.md").write_text(render_campaign(summary))
    log(
        f"primary criterion: {summary['primary']['verdict']} "
        f"(mean {summary['primary']['mean']}, ci95 {summary['primary']['ci95']})"
    )
    return summary


def _tuples(values: Mapping[str, Any]) -> dict[str, Any]:
    return {k: tuple(v) if isinstance(v, list) else v for k, v in values.items()}


def repool_campaign(workdir: Path, log: Callable[[str], None] = print) -> dict[str, Any]:
    """Recompute the pooled summary of a finished campaign from its cluster reports with the
    current pooling and rendering code, without retraining: the settings and cluster rows of
    `campaign.json` give the configurations and metadata; `campaign.json` and `campaign.md`
    are rewritten."""
    previous = json.loads((workdir / "campaign.json").read_text())
    settings = previous["settings"]
    campaign = CampaignConfig(**_tuples(settings["campaign"]))
    sdpo = SDPOConfig(**_tuples(settings["sdpo_config"]))
    pipeline = PipelineConfig(**_tuples(settings["pipeline_config"]))
    clusters = [
        {
            "cluster": row["cluster"],
            "profile": row["profile"],
            "seed": row["seed"],
            "elapsed_s": row.get("elapsed_s"),
            "raw_export_sha256": row.get("raw_export_sha256"),
            "report": json.loads(
                (workdir / row["cluster"] / "chaine" / "resultats" / "report.json").read_text()
            ),
        }
        for row in previous["clusters"]
    ]
    summary = pool_campaign(clusters, campaign, sdpo, pipeline)
    (workdir / "campaign.json").write_text(json.dumps(summary, indent=1, allow_nan=False) + "\n")
    (workdir / "campaign.md").write_text(render_campaign(summary))
    log(f"primary criterion: {summary['primary']['verdict']} (mean {summary['primary']['mean']})")
    return summary


def cluster_delta(
    block: Mapping[str, Any] | None, policy: str, comparator: str, metric: str = "reward"
) -> float | None:
    """Mean paired delta policy − comparator over the episodes of a block, recomputed from
    per-episode values; None when either policy is absent."""
    if not block or policy not in block["policies"] or comparator not in block["policies"]:
        return None
    a = np.asarray(block["policies"][policy][metric]["per_episode"], dtype=np.float64)
    b = np.asarray(block["policies"][comparator][metric]["per_episode"], dtype=np.float64)
    return float((a - b).mean())


def _block(report: Mapping[str, Any], path: Sequence[str]) -> Mapping[str, Any] | None:
    """Nested entry of a report (None when any key is missing or empty)."""
    node: Any = report
    for key in path:
        if not isinstance(node, Mapping) or not node.get(key):
            return None
        node = node[key]
    block: Mapping[str, Any] = node
    return block


def _pooled(
    reports: Sequence[Mapping[str, Any]], path: Sequence[str], policy: str, comparator: str
) -> dict[str, Any] | None:
    """Student statistics over clusters of the mean paired delta policy − comparator in the
    block at `path`; None when the comparison is not available in every cluster."""
    values = [cluster_delta(_block(r, path), policy, comparator) for r in reports]
    if not values or any(v is None for v in values):
        return None
    return cluster_test([v for v in values if v is not None])


def _mean_of(values: Sequence[float | None]) -> float | None:
    kept = [v for v in values if v is not None]
    return float(np.mean(kept)) if kept else None


def campaign_deviations(
    campaign: CampaignConfig,
    sdpo: SDPOConfig,
    pipeline: PipelineConfig,
    reports: Sequence[Mapping[str, Any]],
    skipped_secondary: Sequence[str],
) -> list[str]:
    """Every difference between this campaign and the preregistered plan, in French: the
    settings passed and, for each cluster report, the configurations it recorded."""
    out = _differences(asdict(campaign), FROZEN_CAMPAIGN, "")
    out += _differences(asdict(pipeline), FROZEN_PIPELINE, "")
    out += _differences(asdict(sdpo), FROZEN_SDPO, "")
    passed = {**asdict(pipeline), **asdict(sdpo)}
    for scope, key, frozen in (
        ("pipeline", "pipeline_config", FROZEN_PIPELINE),
        ("méthode", "sdpo_config", FROZEN_SDPO),
        ("jumeau", "twin_config", FROZEN_TWIN),
    ):
        for report in reports:
            if key not in report:
                continue
            recorded = report[key]
            # already declared above when the value passed differs from the plan, unless
            # the run recorded something else than what was passed
            out += _differences(
                recorded,
                {
                    name: expected
                    for name, expected in frozen.items()
                    if name not in passed
                    or _as_tuple(passed[name]) == _as_tuple(expected)
                    or _as_tuple(recorded.get(name)) != _as_tuple(passed[name])
                },
                f", {scope} enregistré dans un rapport",
            )
    for report in reports:
        for name, overrides in report.get("variants", {}).items():
            expected = FROZEN_VARIANTS.get(name)
            if expected is not None and overrides != expected:
                out.append(
                    f"Variante `{name}` entraînée avec {overrides} au lieu de {expected} "
                    "(préenregistré)."
                )
    out = list(dict.fromkeys(out))
    missing = [v for v in PREREGISTERED_VARIANTS if v not in pipeline.variants]
    if missing:
        out.append(f"Variantes préenregistrées non demandées : {', '.join(missing)}.")
    extra = [v for v in pipeline.variants if v not in PREREGISTERED_VARIANTS]
    if extra:
        out.append(f"Variantes hors préenregistrement entraînées en plus : {', '.join(extra)}.")
    skipped = sorted({name for r in reports for name in r.get("skipped_variants", {})})
    if skipped:
        out.append(
            f"Variantes non disponibles dans le banc, donc non entraînées : {', '.join(skipped)}."
        )
    families = sorted(
        {n for r in reports for n in r["rules"].get("unregistered_preregistered_families", [])}
    )
    if families:
        out.append(
            "Familles de règles préenregistrées absentes du banc (meilleure règle choisie sans "
            f"elles) : {', '.join(families)}."
        )
    continuation = sorted({r["training_protocol"]["continuation"] for r in reports})
    if continuation != [BEST_RULE]:
        out.append(
            "Continuation des branches contrefactuelles à l'entraînement : "
            f"{', '.join(continuation)} au lieu de la meilleure règle réglée."
        )
    if not all(r["training_protocol"]["effect_prior"] for r in reports):
        out.append(
            "Méthodes apprises entraînées sous la configuration de base, sans l'a priori "
            "déclaré sur les effets."
        )
    misspec = sorted({n for r in reports for n in r.get("skipped_misspecifications", {})})
    if misspec:
        out.append(f"Hypothèses S5 non applicables au banc : {', '.join(misspec)}.")
    if skipped_secondary:
        out.append(
            "Comparaisons secondaires impossibles (variante absente), retirées de la famille "
            f"de Holm : {', '.join(skipped_secondary)}."
        )
    if pipeline.oracle_episodes == 0:
        out.append("Oracle de déroulement non calculé.")
    return out


def _differences(actual: Mapping[str, Any], frozen: Mapping[str, Any], scope: str) -> list[str]:
    return [
        f"Paramètre `{name}` = {_show(actual.get(name))} au lieu de {_show(expected)} "
        f"(préenregistré{scope})."
        for name, expected in frozen.items()
        if _as_tuple(actual.get(name)) != _as_tuple(expected)
    ]


def _as_tuple(value: Any) -> tuple[Any, ...]:
    return tuple(value) if isinstance(value, tuple | list) else (value,)


def _show(value: Any) -> str:
    if isinstance(value, tuple | list):
        return "(" + ", ".join(f"{v:g}" if isinstance(v, float) else str(v) for v in value) + ")"
    return f"{value:g}" if isinstance(value, float) else str(value)


def pool_campaign(
    clusters: Sequence[Mapping[str, Any]],
    campaign: CampaignConfig,
    sdpo: SDPOConfig,
    pipeline: PipelineConfig,
) -> dict[str, Any]:
    """Pool cluster reports: exclusion by the fidelity gate, primary criterion (Student
    interval over cluster means, success iff the lower bound is > 0), secondaries S1–S3 with
    Holm, descriptive S4–S6 and the rollout oracle."""
    rows: list[dict[str, Any]] = []
    retained: list[Mapping[str, Any]] = []
    excluded: list[Mapping[str, Any]] = []
    for cluster in clusters:
        report = cluster["report"]
        gate = report["fidelity"]
        delta = cluster_delta(report["held_out_real_weeks"], MAIN, BEST_RULE)
        row = {
            "cluster": cluster["cluster"],
            "profile": cluster["profile"],
            "seed": cluster["seed"],
            "elapsed_s": cluster.get("elapsed_s"),
            "raw_export_sha256": cluster.get("raw_export_sha256"),
            "fidelity": {
                "pass": gate["pass"],
                "relative_census_mae": gate["relative_census_mae"],
                "queue_ratio_twin_over_observed": gate["queue_ratio_twin_over_observed"],
                "v1_median_rule": gate.get("v1_median_rule"),
            },
            "retained": bool(gate["pass"]),
            "best_rule": report["rules"]["best"],
            "best_rule_ties": len(report["rules"]["best"].get("tied_with", [])),
            "test_episodes": report["held_out_real_weeks"]["episodes"],
            "primary_delta": delta,
        }
        rows.append(row)
        (retained if gate["pass"] else excluded).append(cluster)
    reports = [c["report"] for c in retained]
    primary = cluster_test(
        [r["primary_delta"] for r in rows if r["retained"] and r["primary_delta"] is not None]
    )
    low = primary["ci95"][0]
    primary["pass"] = bool(len(reports) >= 2 and low is not None and low > 0)
    primary["verdict"] = "SUCCES" if primary["pass"] else "ECHEC"
    primary["degrees_of_freedom"] = max(primary["clusters"] - 1, 0)

    secondary: dict[str, Any] = {}
    skipped_secondary = []
    for key, policy, comparator, label in SECONDARY:
        pooled = _pooled(reports, ("held_out_real_weeks",), policy, comparator)
        if pooled is None:
            skipped_secondary.append(key)
            secondary[key] = {"label": label, "policy": policy, "comparator": comparator}
            secondary[key]["skipped"] = "variante absente d'au moins une grappe retenue"
        else:
            secondary[key] = {"label": label, "policy": policy, "comparator": comparator, **pooled}
    corrected = holm(
        {k: v["p_value"] for k, v in secondary.items() if "skipped" not in v}, alpha=0.05
    )
    for key, entry in corrected.items():
        secondary[key].update(entry)

    weights: dict[str, Any] = {}
    blocks = [r.get("outlier_weight_sensitivity") for r in reports]
    if reports and all(blocks):
        keys = [k for k in blocks[0]["by_weight"] if all(k in b["by_weight"] for b in blocks)]
        for key in keys:
            weights[key] = {
                name: _pooled(
                    reports,
                    ("outlier_weight_sensitivity", "by_weight", key, "evaluation"),
                    name,
                    BEST_RULE,
                )
                for name in WEIGHT_SENSITIVITY_POLICIES
            }
    robustness: dict[str, Any] = {}
    if reports:
        scenarios = [s for s in reports[0]["misspecification"] if _in_all(reports, s)]
        for scenario in scenarios:
            robustness[scenario] = {
                name: _pooled(reports, ("misspecification", scenario), name, BEST_RULE)
                for name in (USUAL, "grpo", MAIN)
            }
    alignment: dict[str, Any] = {}
    for name in sorted({n for r in reports for n in r["causal_alignment"]}):
        entries = [r["causal_alignment"].get(name) for r in reports]
        alignment[name] = {
            metric: _mean_of([e[metric] if e else None for e in entries])
            for metric in (
                "spearman_logits_vs_counterfactual",
                "top1_agreement",
                "mean_regret_policy",
                "mean_regret_no_action",
            )
        }
        alignment[name]["clusters"] = sum(1 for e in entries if e)
    timing: dict[str, Any] = {}
    for name in REQUEST_TIMING_POLICIES:
        entries = [(r.get("request_timing") or {}).get(name) for r in reports]
        if entries and all(entries):
            timing[name] = pool_request_timing([e for e in entries if e])
    oracle_pool = None
    if reports and all(r.get("oracle_subset") for r in reports):
        oracle_pool = {
            name: _pooled(reports, ("oracle_subset",), name, BEST_RULE) for name in (ORACLE, MAIN)
        }
    summary = {
        "schema": "HOSPITALOS_TWIN_CAMPAIGN_1",
        "status": "PROTOTYPE_UNVALIDATED",
        "data": "exports synthétiques de substitution uniquement",
        "preregistration": "docs/twin/PREREGISTRATION_BANC_V2.md",
        "primary_criterion": PRIMARY_CRITERION,
        "settings": {
            "campaign": asdict(campaign),
            "sdpo_config": asdict(sdpo),
            "pipeline_config": asdict(pipeline),
        },
        "clusters": rows,
        "excluded": [
            {"cluster": c["cluster"], "reason": "porte de fidélité en échec"} for c in excluded
        ],
        "primary": primary,
        "secondary": secondary,
        "descriptive": {
            "S4_outlier_weight": weights,
            "S5_misspecification": robustness,
            "S6_alignment": alignment,
            "oracle_subset": oracle_pool,
            "request_timing": timing,
            "hint_weight_steps": hint_weight_steps(reports),
            "fidelity_item3": fidelity_item3(rows),
        },
        "deviations": campaign_deviations(campaign, sdpo, pipeline, reports, skipped_secondary),
        "declared_choices": list(DECLARED_CHOICES),
    }
    clean: dict[str, Any] = sanitize(summary)
    return clean


def pool_request_timing(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pool the per-cluster `request_timing` of one policy: counts are means per cluster
    (zeros included); shares are pooled over the clusters with effective requests, weighted
    by their freed bed-hours (beyond-horizon share and median lead weighted by effective
    requests), with that number of clusters reported (review R2, minor 3)."""
    active = [e for e in entries if e["effective_requests"] and e["freed_bed_h"]]
    freed = sum(e["freed_bed_h"] for e in active)
    effective = sum(e["effective_requests"] for e in active)

    def weighted(metric: str, weight: str, total: float) -> float | None:
        if not total:
            return None
        return float(sum(e[metric] * e[weight] for e in active) / total)

    return {
        "clusters": len(entries),
        "clusters_with_effective_requests": len(active),
        "horizon_h": entries[0]["horizon_h"],
        "requests": _mean_of([e["requests"] for e in entries]),
        "effective_requests": _mean_of([e["effective_requests"] for e in entries]),
        "pending_true_need_at_end": _mean_of([e["pending_true_need_at_end"] for e in entries]),
        "share_freed_within_episode": weighted("share_freed_within_episode", "freed_bed_h", freed),
        "share_freed_within_horizon": weighted("share_freed_within_horizon", "freed_bed_h", freed),
        "share_new_exit_beyond_horizon": weighted(
            "share_new_exit_beyond_horizon", "effective_requests", effective
        ),
        "median_request_to_new_exit_h": weighted(
            "median_request_to_new_exit_h", "effective_requests", effective
        ),
    }


def hint_weight_steps(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Sign of every per-iteration change of beta (from the prior) of the distilled variants
    that learn it (review R1, M2): all non-negative means beta rose by construction."""
    non_negative = total = 0
    for report in reports:
        prior = (report.get("sdpo_config") or {}).get("hint_prior")
        for name in DISTILLED_LEARNED_BETA:
            history = ((report.get("training") or {}).get(name) or {}).get("history")
            if not prior or not history:
                continue
            for kind in ACTION_TYPES:
                for h, hint in enumerate(HINTS):
                    previous = float(prior[h])
                    for entry in history:
                        value = float(entry[f"hint_weight_{kind}_{hint}"])
                        non_negative += value - previous >= -1e-12
                        total += 1
                        previous = value
    return {"variants": list(DISTILLED_LEARNED_BETA), "non_negative": non_negative, "total": total}


def fidelity_item3(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Bench v2 item 3 against the v1 usual practice, on the retained clusters (review R1,
    minor 1): queue-hour ratio closer to 1, and census error, cluster by cluster."""
    pairs = [
        (row["fidelity"], row["fidelity"]["v1_median_rule"])
        for row in rows
        if row["retained"] and row["fidelity"].get("v1_median_rule")
    ]
    pairs = [(v2, v1) for v2, v1 in pairs if v2["queue_ratio_twin_over_observed"] is not None]
    pairs = [(v2, v1) for v2, v1 in pairs if v1["queue_ratio_twin_over_observed"] is not None]
    if not pairs:
        return None
    return {
        "clusters": len(pairs),
        "mean_queue_ratio_v2": _mean_of([v2["queue_ratio_twin_over_observed"] for v2, _ in pairs]),
        "mean_queue_ratio_v1": _mean_of([v1["queue_ratio_twin_over_observed"] for _, v1 in pairs]),
        "queue_ratio_v2_closer_to_one": sum(
            abs(v2["queue_ratio_twin_over_observed"] - 1)
            < abs(v1["queue_ratio_twin_over_observed"] - 1)
            for v2, v1 in pairs
        ),
        "census_mae_v2_lower": sum(
            v2["relative_census_mae"] < v1["relative_census_mae"] for v2, v1 in pairs
        ),
    }


def _item3_conclusion(item3: Mapping[str, Any]) -> str:
    """Descriptive reading of bench v2 item 3 (review R2, minor 5): the claimed correction of
    the wait underestimation counts as confirmed only if the mean v2 ratio is within 5 % of 1
    (threshold fixed after review R2, descriptive, no test)."""
    v2, v1 = item3["mean_queue_ratio_v2"], item3["mean_queue_ratio_v1"]
    if v2 is None or v1 is None:
        return ""
    if abs(v2 - 1) <= 0.05:
        return "Correction de la sous-estimation de l'attente : confirmée (ratio moyen à ±5 %)."
    return (
        "Correction de la sous-estimation de l'attente : **non confirmée** ; le jumeau reste "
        f"{abs(1 - v2):.0%} {'sous' if v2 < 1 else 'au-dessus de'} l'attente observée "
        f"(banc v1 : {abs(1 - v1):.0%})."
    )


def _in_all(reports: Sequence[Mapping[str, Any]], scenario: str) -> bool:
    return all(scenario in r["misspecification"] for r in reports)


def _interval(entry: Mapping[str, Any] | None) -> str:
    if not entry or entry.get("mean") is None:
        return "—"
    low, high = entry["ci95"]
    if low is None:
        return f"{entry['mean']:+.1f}"
    return f"{entry['mean']:+.1f} [{low:+.1f} ; {high:+.1f}]"


def render_campaign(summary: Mapping[str, Any]) -> str:
    primary = summary["primary"]
    verdict = (
        "SUCCÈS : la borne basse de l'IC 95 % est > 0"
        if primary["pass"]
        else "ÉCHEC : pas de preuve que l'hybride bat la meilleure règle"
    )
    lines = [
        "# Campagne préenregistrée du banc v2 : hybride RL + SDPO contre la meilleure règle",
        "",
        f"Statut : `{summary['status']}` · {summary['data']} · préenregistrement : "
        f"`{summary['preregistration']}`. Ces chiffres ne décrivent aucun hôpital.",
        "",
        "## Critère principal (texte préenregistré)",
        "",
        *[f"> {line}" if line else ">" for line in summary["primary_criterion"].splitlines()],
        "",
        f"## Verdict : {verdict}",
        "",
        f"Δ moyen (hybride RL + SDPO − meilleure règle) : {_interval(primary)} patient-heures "
        f"équivalentes par semaine de test, sur {primary['clusters']} grappes retenues "
        f"({primary['degrees_of_freedom']} ddl).",
        "",
        "## Grappes",
        "",
        "| Grappe | Profil | Graine | Erreur rel. recensement | Ratio file jumeau/observé "
        "| Ratio file v1 | Retenue | Meilleure règle | Ex aequo | Δ hybride − meilleure règle "
        "| Semaines de test | Durée (s) |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in summary["clusters"]:
        fid, best = row["fidelity"], row["best_rule"]
        v1 = fid.get("v1_median_rule") or {}
        lines.append(
            f"| {row['cluster']} | {row['profile']} | {row['seed']} | "
            f"{fid['relative_census_mae']:.1%} | "
            f"{_optional(fid['queue_ratio_twin_over_observed'], '{:.2f}')} | "
            f"{_optional(v1.get('queue_ratio_twin_over_observed'), '{:.2f}')} | "
            f"{'oui' if row['retained'] else 'non'} | "
            f"{best['family']} ({_params(best['params'])}) | {row.get('best_rule_ties', '—')} | "
            f"{_optional(row['primary_delta'], '{:+.1f}')} | {row['test_episodes']} | "
            f"{_optional(row['elapsed_s'], '{:.0f}')} |"
        )
    lines += [
        "",
        "Ex aequo : autres points de grille de même récompense de réglage que la meilleure règle "
        "(la valeur retenue vient alors du départage). La plupart sont structurels : h = 0 et "
        "h = 1 donnent la même politique, car tout patient encore en file à la décision a "
        "attendu au moins 1 h ; les autres viennent d'un axe non contraignant (f, budget de "
        "demandes saturé). Ratio file v1 : même rejeu avec la pratique habituelle du banc v1 "
        "(délai médian).",
    ]
    item3 = summary["descriptive"].get("fidelity_item3")
    if item3:
        lines += [
            "",
            "Item 3 du banc v2 (délai d'hébergement tiré par patient au lieu de la médiane) : "
            f"ratio moyen des heures de file {item3['mean_queue_ratio_v2']:.3f} contre "
            f"{item3['mean_queue_ratio_v1']:.3f} au banc v1 ; plus proche de 1 dans "
            f"{item3['queue_ratio_v2_closer_to_one']} grappes sur {item3['clusters']} ; erreur "
            f"de recensement plus faible dans {item3['census_mae_v2_lower']} grappes sur "
            f"{item3['clusters']}. {_item3_conclusion(item3)}",
        ]
    lines += ["", "## Exclusions", ""]
    if summary["excluded"]:
        lines += [f"- {e['cluster']} : {e['reason']}." for e in summary["excluded"]]
    else:
        lines.append("Aucune grappe exclue.")
    lines += [
        "",
        "## Critères secondaires (Holm sur la famille S1–S3, α = 0,05)",
        "",
        "| Comparaison | Description | Grappes | Δ moyen [IC 95 %] | p | p Holm | Rejet |",
        "|---|---|---|---|---|---|---|",
    ]
    for key, entry in summary["secondary"].items():
        if "skipped" in entry:
            lines.append(f"| {key} | {entry['label']} | — | non calculée : {entry['skipped']} |||")
            continue
        lines.append(
            f"| {key} | {entry['label']} | {entry['clusters']} | {_interval(entry)} | "
            f"{_optional(entry['p_value'], '{:.3f}')} | {entry['p_holm']:.3f} | "
            f"{'oui' if entry['reject'] else 'non'} |"
        )
    steps = summary["descriptive"].get("hint_weight_steps")
    if steps and steps["total"]:
        lines += [
            "",
            f"Pas de β ≥ 0 : {steps['non_negative']} sur {steps['total']} (variantes "
            f"{', '.join(steps['variants'])}, toutes grappes et itérations) : β croît par "
            "construction (voir les choix déclarés), S3 ne mesure pas une lecture des indices "
            "apprise des données.",
        ]
    descriptive = summary["descriptive"]
    lines += [
        "",
        "## Descriptifs, sans test",
        "",
        "### S4 : sensibilité au poids de l'hébergement (règles re-réglées, ré-entraînement)",
        "",
    ]
    if descriptive["S4_outlier_weight"]:
        lines += ["| Poids | Politique | Δ vs meilleure règle du poids |", "|---|---|---|"]
        for key, by_policy in descriptive["S4_outlier_weight"].items():
            for name, entry in by_policy.items():
                lines.append(f"| {key} | {name} | {_interval(entry)} |")
    else:
        lines.append("Non calculé.")
    lines += [
        "",
        "### S5 : robustesse des politiques figées aux hypothèses alternatives",
        "",
        "| Hypothèse | Politique | Δ vs meilleure règle |",
        "|---|---|---|",
    ]
    for scenario, by_policy in descriptive["S5_misspecification"].items():
        for name, entry in by_policy.items():
            lines.append(f"| {scenario} | {name} | {_interval(entry)} |")
    lines += [
        "",
        "### S6 : alignement contrefactuel (diagnostic, circulaire pour les variantes distillées)",
        "",
        "| Politique | Grappes | Spearman | Top-1 | Regret moyen | Regret « ne rien faire » |",
        "|---|---|---|---|---|---|",
    ]
    for name, entry in descriptive["S6_alignment"].items():
        lines.append(
            f"| {name} | {entry['clusters']} | "
            f"{_optional(entry['spearman_logits_vs_counterfactual'], '{:.2f}')} | "
            f"{_optional(entry['top1_agreement'], '{:.0%}')} | "
            f"{_optional(entry['mean_regret_policy'], '{:.2f}')} | "
            f"{_optional(entry['mean_regret_no_action'], '{:.2f}')} |"
        )
    timing = descriptive.get("request_timing")
    if timing:
        lines += [
            "",
            "### Levier différé `demander_aval` : ce que voient l'évaluation et l'horizon "
            "(revue R1, M1)",
            "",
            "Semaines de test. Demandes, efficaces et en attente : moyennes par grappe (zéros "
            "compris). Parts : lits-heures libérés par les demandes anticipées efficaces (entre "
            "la nouvelle sortie et la sortie en pratique habituelle), agrégés sur les grappes où "
            "la politique a des demandes efficaces, pondérés par ces lits-heures ; médiane : "
            "moyenne des médianes pondérée par les demandes efficaces.",
            "",
            "| Politique | Grappes avec demandes efficaces | Demandes | Efficaces "
            "| En attente à la fin | Libérés dans l'épisode | Libérés dans l'horizon "
            "| Sortie au-delà de l'horizon | Médiane demande → sortie (h) |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, entry in timing.items():
            active = entry.get("clusters_with_effective_requests", "—")
            lines.append(
                f"| {name} | {active} / {entry['clusters']} | "
                f"{_optional(entry['requests'], '{:.0f}')} | "
                f"{_optional(entry['effective_requests'], '{:.0f}')} | "
                f"{_optional(entry['pending_true_need_at_end'], '{:.0f}')} | "
                f"{_optional(entry['share_freed_within_episode'], '{:.0%}')} | "
                f"{_optional(entry['share_freed_within_horizon'], '{:.0%}')} | "
                f"{_optional(entry['share_new_exit_beyond_horizon'], '{:.0%}')} | "
                f"{_optional(entry['median_request_to_new_exit_h'], '{:.0f}')} |"
            )
        lines += ["", f"Horizon contrefactuel : {next(iter(timing.values()))['horizon_h']} h."]
    lines += [
        "",
        "### Oracle de déroulement sur la meilleure règle (hors critère ; clairvoyant : ses "
        "branches jouent le futur réalisé de la semaine de test)",
        "",
    ]
    if descriptive["oracle_subset"]:
        lines += ["| Politique | Δ vs meilleure règle (sous-ensemble) |", "|---|---|"]
        for name, entry in descriptive["oracle_subset"].items():
            lines.append(f"| {name} | {_interval(entry)} |")
    else:
        lines.append("Non calculé.")
    lines += ["", "## Écarts déclarés au préenregistrement", ""]
    lines += [f"- {d}" for d in summary["deviations"]] or ["Aucun."]
    lines += ["", "## Choix d'implémentation déclarés", ""]
    lines += [f"- {d}" for d in summary["declared_choices"]]
    lines.append("")
    return "\n".join(lines)
