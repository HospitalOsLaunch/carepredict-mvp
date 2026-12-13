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
from .env import DigitalTwin, Policy, TwinConfig, sample_effects, usual_practice
from .evaluate import (
    MISSPECIFICATIONS,
    applicable_overrides,
    causal_alignment,
    cluster_test,
    fidelity,
    holm,
    oracle,
    paired_evaluation,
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
from .sdpo import SDPOConfig, TrainingResult, train_sdpo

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
    # INTEGRATION: needs SDPOConfig.learn_hint_weights (method worker). Until that field
    # exists the variant is skipped and reported (`skipped_variants`); nothing to plug here.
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
            seed=pipeline.seed + w,
            median_cutoff_h=168 * split,
        )
        for w in weeks
    )
    return Prepared(export, records, train, split, config, weeks, episodes)


def fidelity_gate(prepared: Prepared, pipeline: PipelineConfig) -> dict[str, Any]:
    """Usual-practice replay of the test weeks against the observed census and queue."""
    rows = [
        {"week": w, **fidelity(prepared.records, 168 * w, ep, prepared.twin_config)}
        for w, ep in zip(prepared.test_weeks, prepared.test_episodes, strict=True)
    ]
    mae = float(np.mean([r["census_relative_mae"] for r in rows]))
    queue_twin = sum(r["twin_queue_h"] for r in rows)
    queue_observed = sum(r["observed_queue_h"] for r in rows)
    ratio = queue_twin / queue_observed if queue_observed else None
    low, high = pipeline.fidelity_queue_ratio
    ok = mae <= pipeline.fidelity_max_relative_mae and (ratio is not None and low <= ratio <= high)
    return {
        "relative_census_mae": mae,
        "queue_ratio_twin_over_observed": ratio,
        "pass": ok,
        "weeks": rows,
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

    @property
    def best_policy(self) -> PolicyFactory:
        return self.policies[self.best_family]

    def summary(self) -> dict[str, Any]:
        return {
            "best": {
                "family": self.best_family,
                "params": dict(self.best_params),
                "training_reward": self.best_training_reward,
            },
            "families": self.families,
            "tie_break": TIE_BREAK,
        }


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
    broken deterministically by `TIE_BREAK` (earlier family, then later grid point). The
    caller must pass training episodes only: this function never sees a test week."""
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
            "grid": [
                {"params": dict(params), "training_reward": reward}
                for params, reward in zip(family.grid, rewards, strict=True)
            ],
        }
        candidates += [(reward, -fi, i) for i, reward in enumerate(rewards)]
    reward, neg_fi, gi = max(candidates)
    best = families[-neg_fi]
    return TunedRules(
        best_family=best.name,
        best_params=dict(best.grid[gi]),
        best_training_reward=reward,
        policies=policies,
        families=summary,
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


def training_protocol(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "continuation": BEST_RULE if "continuation" in arguments else USUAL,
        "effect_prior": "config_sampler" in arguments,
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
    tuning = make_tuning_episodes(factory, pipeline.tuning_episodes, pipeline.seed + 7)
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
            seed=pipeline.seed + 100 + w,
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
        "training_protocol": training_protocol(
            protocol_training_arguments(tuned.best_policy, config)
        ),
        "pipeline_config": asdict(pipeline),
        "fidelity": gate,
        "rules": {
            **tuned.summary(),
            "tuning_episodes": {
                "count": len(tuning),
                "seed": pipeline.seed + 7,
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
            }
            for name, result in trained.items()
        },
        "held_out_real_weeks": held_out,
        "held_out_stressed_weeks": stressed,
        "misspecification": misspecified,
        "skipped_misspecifications": skipped_misspecifications,
        "oracle_subset": oracle_summary,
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
        "| Famille | Meilleur point de grille | Récompense moyenne d'apprentissage |",
        "|---|---|---|",
    ]
    for name, entry in rules["families"].items():
        lines.append(
            f"| {name} | {_params(entry['best_params'])} | {entry['best_training_reward']:+.1f} |"
        )
    lines += [
        "",
        f"Meilleure règle (`{BEST_RULE}`, comparateur de toutes les comparaisons appariées) : "
        f"{best['family']} ({_params(best['params'])}). Départage : {rules['tie_break']}.",
    ]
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
        ("Sous-ensemble avec l'oracle de déroulement sur la meilleure règle", "oracle_subset"),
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


PREREGISTERED_CAMPAIGN: dict[str, Any] = {
    "profiles": ("A", "B", "C"),
    "seeds": (0, 1, 2),
    "weeks": 30,
    "test_weeks": 11,
    "tail_h": 72,
    "tuning_episodes": 8,
    "thresholds": HOSTING_THRESHOLDS_H,
    "request_fractions": REQUEST_FRACTIONS,
    "outlier_weight_grid": (2.0, 6.0, 12.0),
    "iterations": 12,
    "episodes_per_iteration": 4,
    "group_size": 6,
    "horizon_h": 72,
    "feedback_every_h": 6,
    "rl_weight": 0.5,
}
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
    ("S3", MAIN, "professeur_fige", "hybride − professeur figé (apport de l'apprentissage des β)"),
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
    "(≈ 87 % mesurés sur 30 semaines, graines 0–2).",
    "Graine d'une grappe : la même graine sert à l'export de substitution, au réglage, à "
    "l'entraînement et aux tirages des rejeux.",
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
    "normalisé de 0,25 par itération (moyenne / moyenne quadratique des gradients par état). "
    "Les poids β montent en partie par construction (l'indice contient la récompense).",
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
            replace(sdpo, seed=seed),
            replace(pipeline, seed=seed),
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
    """Every difference between this campaign and the preregistered plan, in French."""
    actual = {
        "profiles": campaign.profiles,
        "seeds": campaign.seeds,
        "weeks": campaign.weeks,
        "test_weeks": pipeline.test_weeks,
        "tail_h": pipeline.tail_h,
        "tuning_episodes": pipeline.tuning_episodes,
        "thresholds": pipeline.thresholds,
        "request_fractions": pipeline.request_fractions,
        "outlier_weight_grid": pipeline.outlier_weight_grid,
        "iterations": sdpo.iterations,
        "episodes_per_iteration": sdpo.episodes_per_iteration,
        "group_size": sdpo.group_size,
        "horizon_h": sdpo.horizon_h,
        "feedback_every_h": sdpo.feedback_every_h,
        "rl_weight": sdpo.rl_weight,
    }
    out = [
        f"Paramètre `{name}` = {_show(actual[name])} au lieu de {_show(expected)} (préenregistré)."
        for name, expected in PREREGISTERED_CAMPAIGN.items()
        if _as_tuple(actual[name]) != _as_tuple(expected)
    ]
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
            },
            "retained": bool(gate["pass"]),
            "best_rule": report["rules"]["best"],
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
        },
        "deviations": campaign_deviations(campaign, sdpo, pipeline, reports, skipped_secondary),
        "declared_choices": list(DECLARED_CHOICES),
    }
    clean: dict[str, Any] = sanitize(summary)
    return clean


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
        "| Retenue | Meilleure règle | Δ hybride − meilleure règle | Semaines de test "
        "| Durée (s) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in summary["clusters"]:
        fid, best = row["fidelity"], row["best_rule"]
        lines.append(
            f"| {row['cluster']} | {row['profile']} | {row['seed']} | "
            f"{fid['relative_census_mae']:.1%} | "
            f"{_optional(fid['queue_ratio_twin_over_observed'], '{:.2f}')} | "
            f"{'oui' if row['retained'] else 'non'} | "
            f"{best['family']} ({_params(best['params'])}) | "
            f"{_optional(row['primary_delta'], '{:+.1f}')} | {row['test_episodes']} | "
            f"{_optional(row['elapsed_s'], '{:.0f}')} |"
        )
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
    lines += ["", "### Oracle de déroulement sur la meilleure règle (hors critère)", ""]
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
