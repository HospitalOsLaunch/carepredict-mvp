"""Strict temporal split, augmented hybrid RL + SDPO training and paired held-out evaluation.

Protocol guarantees:
- training sees the export as it would have been extracted at the split time (`as_of`):
  no exit, decision or stay after the cutoff;
- test weeks are exact replays started from the observed census, followed by a 72-hour tail
  under usual practice that charges costs pushed past the decision window;
- baselines (including one- and two-parameter rules) are tuned on training episodes only;
- a fidelity gate flags the whole report as not interpretable when the twin does not
  reproduce the observed census and queue of the test weeks.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import platform
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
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
from .calibrate import RecordSet, as_of, calibrate, to_records, usual_hosting_delay
from .contract import DESTINATIONS, load_export, require_pseudonymized
from .env import DigitalTwin, Policy, TwinConfig, usual_practice
from .evaluate import (
    causal_alignment,
    fidelity,
    oracle,
    paired_evaluation,
    sanitize,
    sensitivity,
)
from .policy import expert_rule, hosting_and_downstream_rule, hosting_rule
from .sdpo import SDPOConfig, TrainingResult, train_sdpo

MAIN = "hybride_rl_sdpo"
BASELINE = "regle_hebergement"  # strongest simple comparator: one tuned threshold
VARIANTS: dict[str, dict[str, Any]] = {
    "grpo": {"rl_weight": 1.0},  # scalar counterfactual reward only
    "sdpo_pur": {"rl_weight": 0.0},
    "sc_sdpo": {"pass_rate_alpha": 0.5},
    "indice_complet": {"hint": "full"},
}
PolicyFactory = Callable[[DigitalTwin], Policy]


@dataclass(frozen=True)
class PipelineConfig:
    test_weeks: int = 4
    tail_h: int = 72
    parametric_share: float = 0.3
    variants: tuple[str, ...] = tuple(VARIANTS)
    oracle_episodes: int = 2
    tuning_episodes: int = 8
    thresholds: tuple[int, ...] = (0, 1, 2, 3, 4, 6)
    fidelity_max_relative_mae: float = 0.15
    fidelity_queue_ratio: tuple[float, float] = (0.67, 1.5)
    seed: int = 0


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def episode_factory(
    train: RecordSet, share: float, last_week: int
) -> Callable[[np.random.Generator], Episode]:
    """Augmented training episodes from training records only, each started from an
    observed census: week-block bootstrap or aggregate generation, then perturbed."""
    calibration = calibrate(train)

    def make(rng: np.random.Generator) -> Episode:
        perturbation = sample_perturbation(rng, len(train.units), 168)
        if rng.random() < share:
            week = int(rng.integers(train.burn_in_weeks, last_week))
            initial = snapshot(train, 168 * week, rng, perturbation.aval_scale)
            return parametric_episode(
                calibration, rng, weeks=1, perturbation=perturbation, initial=initial
            )
        return bootstrap_episode(
            train, rng, weeks=1, perturbation=perturbation, last_week=last_week
        )

    return make


def stress_scenarios() -> tuple[Perturbation, Perturbation]:
    aval = tuple(1.6 if name in ("smr", "ehpad", "had") else 1.0 for name in DESTINATIONS)
    return (
        Perturbation(family="crise_aval", aval_scale=aval),
        Perturbation(family="epidemie", surge=(0, 168, 1.3)),
    )


def tune_rule(
    make_rule: Callable[[int], PolicyFactory],
    factory: Callable[[np.random.Generator], Episode],
    config: TwinConfig,
    thresholds: tuple[int, ...],
    episodes: int,
    seed: int,
) -> tuple[int, dict[int, float]]:
    """Pick the threshold with the best mean reward on training episodes (never on test)."""
    rng = np.random.default_rng(seed)
    tuning = [factory(rng) for _ in range(episodes)]
    rewards: dict[int, float] = {}
    for threshold in thresholds:
        totals = []
        for episode in tuning:
            twin = DigitalTwin(episode, config)
            state = twin.reset()
            twin.rollout(state, make_rule(threshold)(twin))
            totals.append(state.totals["reward"])
        rewards[threshold] = float(np.mean(totals))
    return max(rewards, key=lambda t: (rewards[t], t)), rewards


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
    twin_config = twin_config or TwinConfig()
    stays, capacity = pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv"
    export = load_export(stays, capacity)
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
    hosting = usual_hosting_delay(train)
    if hosting is not None:
        twin_config = replace(twin_config, outlier_after_h=hosting)
    output.mkdir(parents=True, exist_ok=True)
    calibrate(train).save(output / "calibration.json")
    log(
        f"{len(records.records)} stays ({export.censored} in progress at extraction), "
        f"{records.weeks} weeks: burn-in {records.burn_in_weeks}, train up to week {split}, "
        f"test weeks {split}-{records.weeks - 2}, tail {pipeline.tail_h} h"
    )

    test_weeks = range(split, records.weeks - 1)
    test_episodes = [
        replay_episode(records, w, 1, tail_h=pipeline.tail_h, seed=pipeline.seed + w)
        for w in test_weeks
    ]
    fidelity_rows = [
        {"week": w, **fidelity(records, 168 * w, ep, twin_config)}
        for w, ep in zip(test_weeks, test_episodes, strict=True)
    ]
    mae = float(np.mean([r["census_relative_mae"] for r in fidelity_rows]))
    queue_twin = sum(r["twin_queue_h"] for r in fidelity_rows)
    queue_observed = sum(r["observed_queue_h"] for r in fidelity_rows)
    ratio = queue_twin / queue_observed if queue_observed else None
    low, high = pipeline.fidelity_queue_ratio
    fidelity_ok = mae <= pipeline.fidelity_max_relative_mae and (
        ratio is not None and low <= ratio <= high
    )
    log(
        f"fidelity: census relative MAE {mae:.1%}, queue-hours twin/observed "
        f"{'n/a' if ratio is None else f'{ratio:.2f}'} -> {'PASS' if fidelity_ok else 'FAIL'}"
    )

    factory = episode_factory(train, pipeline.parametric_share, last_week=split - 1)
    trained: dict[str, TrainingResult] = {}
    for name in (MAIN, *pipeline.variants):
        log(f"training {name}")
        trained[name] = train_sdpo(
            factory, twin_config, replace(sdpo, **VARIANTS.get(name, {})), log=log
        )
    trained[MAIN].policy.save(output / "policy.json")

    tuned: dict[str, Any] = {}
    policies: dict[str, PolicyFactory] = {
        "pratique_habituelle": lambda twin: usual_practice,
        "regle_aval": expert_rule,
    }
    for name, make_rule in (
        ("regle_hebergement", hosting_rule),
        ("regle_hebergement_aval", hosting_and_downstream_rule),
    ):
        best, curve = tune_rule(
            make_rule,
            factory,
            twin_config,
            pipeline.thresholds,
            pipeline.tuning_episodes,
            pipeline.seed + 7,
        )
        tuned[name] = {"threshold_h": best, "training_reward_by_threshold": curve}
        policies[name] = make_rule(best)
        log(f"{name}: threshold {best} h tuned on training episodes")
    for name, result in trained.items():
        policies[name] = result.policy.greedy

    log("paired evaluation on held-out real weeks (with tail)")
    held_out = paired_evaluation(test_episodes, policies, twin_config, baseline=BASELINE)
    scenarios = stress_scenarios()
    stress_episodes = [
        stressed_replay(
            records,
            w,
            1,
            scenarios[i % 2],
            tail_h=pipeline.tail_h,
            seed=pipeline.seed + 100 + w,
        )
        for i, w in enumerate(test_weeks)
    ]
    stressed = paired_evaluation(stress_episodes, policies, twin_config, baseline=BASELINE)
    robust_names = ("pratique_habituelle", "regle_hebergement", "regle_hebergement_aval", "grpo")
    robust = {name: policies[name] for name in (*robust_names, MAIN) if name in policies}
    log("robustness to misspecified twin hypotheses")
    misspecified = sensitivity(test_episodes, robust, twin_config)
    oracle_summary = None
    if pipeline.oracle_episodes:
        log("twin lookahead reference (oracle) on a subset")
        oracle_summary = paired_evaluation(
            test_episodes[: pipeline.oracle_episodes],
            {
                "pratique_habituelle": policies["pratique_habituelle"],
                "regle_hebergement": policies["regle_hebergement"],
                MAIN: policies[MAIN],
                "oracle_jumeau": oracle(sdpo.horizon_h),
            },
            twin_config,
        )
    alignment = {
        name: causal_alignment(result.policy, test_episodes, twin_config, horizon_h=sdpo.horizon_h)
        for name, result in trained.items()
    }
    report = {
        "schema": "HOSPITALOS_TWIN_REPORT_3",
        "status": "PROTOTYPE_UNVALIDATED",
        "interpretable": fidelity_ok,
        "claim_scope": (
            "contrefactuels du jumeau sous ses hypothèses structurelles ; aucun effet causal "
            "identifié sur un hôpital réel"
        ),
        "runtime": {"python": platform.python_version(), "numpy": np.__version__},
        "inputs_sha256": {"sejours.csv": _digest(stays), "capacite.csv": _digest(capacity)},
        "split": {
            "burn_in_weeks": records.burn_in_weeks,
            "train_weeks": split,
            "test_weeks": pipeline.test_weeks,
            "tail_h": pipeline.tail_h,
            "unit_count": len(records.units),
            "stays_in_progress_at_extraction": export.censored,
            "training_stays_censored_at_cutoff": sum(r.censored for r in train.records),
        },
        "twin_config": asdict(twin_config),
        "sdpo_config": asdict(sdpo),
        "variants": {name: VARIANTS.get(name, {}) for name in trained},
        "pipeline_config": asdict(pipeline),
        "fidelity": {
            "relative_census_mae": mae,
            "queue_ratio_twin_over_observed": ratio,
            "pass": fidelity_ok,
            "weeks": fidelity_rows,
        },
        "tuned_baselines": tuned,
        "training": {
            name: {
                "history": result.history,
                "branch_hours": result.branch_hours,
                "hint_weights": result.hint_weights.tolist(),
            }
            for name, result in trained.items()
        },
        "held_out_real_weeks": held_out,
        "held_out_stressed_weeks": stressed,
        "misspecification": misspecified,
        "oracle_subset": oracle_summary,
        "causal_alignment": alignment,
    }
    clean: dict[str, Any] = sanitize(report)
    (output / "report.json").write_text(json.dumps(clean, indent=1, allow_nan=False) + "\n")
    (output / "report.md").write_text(render(clean))
    return clean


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
    tuned = report["tuned_baselines"]
    lines += [
        "",
        "Seuils des règles réglés sur les épisodes d'apprentissage : "
        + ", ".join(f"{name} = {value['threshold_h']} h" for name, value in tuned.items())
        + ".",
    ]
    metrics = ("ed_wait_h", "outliers", "cancellations", "surge_bed_h", "aval_bed_h", "reward")
    for title, key in (
        ("Semaines de test réelles rejouées", "held_out_real_weeks"),
        ("Semaines de test sous stress (augmentation)", "held_out_stressed_weeks"),
        ("Sous-ensemble avec la référence oracle du jumeau", "oracle_subset"),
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
        "| Récompense |",
        "|---|---|---|---|---|",
    ]
    for scenario, block in report["misspecification"].items():
        for name, entry in block["policies"].items():
            if name != block["reference"]:
                cells = " | ".join(_fmt(entry[m]) for m in ("ed_wait_h", "outliers", "reward"))
                lines.append(f"| {scenario} | {name} | {cells} |")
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
