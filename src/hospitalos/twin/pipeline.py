"""Temporal split, augmented hybrid RL + SDPO training and paired held-out evaluation."""

from __future__ import annotations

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
    stressed_replay,
)
from .calibrate import RecordSet, calibrate, to_records, usual_hosting_delay
from .contract import DESTINATIONS, load_export, require_pseudonymized
from .env import DigitalTwin, Policy, TwinConfig, usual_practice
from .evaluate import causal_alignment, fidelity, oracle, paired_evaluation
from .policy import expert_rule
from .sdpo import SDPOConfig, TrainingResult, train_sdpo

MAIN = "hybride_rl_sdpo"
VARIANTS: dict[str, dict[str, Any]] = {
    "grpo": {"rl_weight": 1.0},  # scalar counterfactual reward only
    "sdpo_pur": {"rl_weight": 0.0},
    "sc_sdpo": {"pass_rate_alpha": 0.5},
    "indice_complet": {"hint": "full"},
}


@dataclass(frozen=True)
class PipelineConfig:
    test_weeks: int = 4
    parametric_share: float = 0.3
    variants: tuple[str, ...] = tuple(VARIANTS)
    oracle_episodes: int = 2
    seed: int = 0


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def episode_factory(train: RecordSet, share: float) -> Callable[[np.random.Generator], Episode]:
    """Augmented training episodes: week-block bootstrap or aggregate generation, perturbed."""
    calibration = calibrate(train)

    def make(rng: np.random.Generator) -> Episode:
        perturbation = sample_perturbation(rng, len(train.units), 168)
        if rng.random() < share:
            return parametric_episode(calibration, rng, weeks=1, perturbation=perturbation)
        return bootstrap_episode(train, rng, weeks=1, perturbation=perturbation)

    return make


def stress_scenarios() -> tuple[Perturbation, Perturbation]:
    aval = tuple(1.6 if name in ("smr", "ehpad", "had") else 1.0 for name in DESTINATIONS)
    return (
        Perturbation(family="crise_aval", aval_scale=aval),
        Perturbation(family="epidemie", surge=(0, 168, 1.3)),
    )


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
    if records.weeks < pipeline.test_weeks + 3:
        raise ValueError("not enough complete weeks for training, warm-up and test")
    split = records.weeks - pipeline.test_weeks
    train = records.window(0, 168 * split)
    hosting = usual_hosting_delay(train)
    if hosting is not None:
        twin_config = replace(twin_config, outlier_after_h=hosting)
    output.mkdir(parents=True, exist_ok=True)
    calibrate(train).save(output / "calibration.json")
    log(
        f"{len(records.records)} stays, {records.weeks} weeks: "
        f"train {split}, test {pipeline.test_weeks}"
    )

    test_weeks = range(split, records.weeks)
    test_episodes = [replay_episode(records, w, 1, seed=pipeline.seed + w) for w in test_weeks]
    fidelity_rows = [
        {"week": w, **fidelity(records.window(168 * (w - 1), 168 * (w + 1)), ep, twin_config)}
        for w, ep in zip(test_weeks, test_episodes, strict=True)
    ]
    mae = np.mean([r["census_mae_per_unit_hour"] for r in fidelity_rows])
    log(f"fidelity census MAE: {mae:.2f} patients/unit-hour")

    factory = episode_factory(train, pipeline.parametric_share)
    trained: dict[str, TrainingResult] = {}
    for name in (MAIN, *pipeline.variants):
        log(f"training {name}")
        config = replace(sdpo, **VARIANTS.get(name, {}))
        trained[name] = train_sdpo(factory, twin_config, config, log=log)
    trained[MAIN].policy.save(output / "policy.json")

    policies: dict[str, Callable[[DigitalTwin], Policy]] = {
        "pratique_habituelle": lambda twin: usual_practice,
        "regle_experte": expert_rule,
    }
    for name, result in trained.items():
        policies[name] = result.policy.greedy
    log("paired evaluation on held-out real weeks")
    held_out = paired_evaluation(test_episodes, policies, twin_config, seed=pipeline.seed)
    scenarios = stress_scenarios()
    stress_episodes = [
        stressed_replay(records, w, 1, scenarios[i % 2], seed=pipeline.seed + 100 + w)
        for i, w in enumerate(test_weeks)
    ]
    stressed = paired_evaluation(stress_episodes, policies, twin_config, seed=pipeline.seed)
    oracle_summary = None
    if pipeline.oracle_episodes:
        log("twin lookahead reference (oracle) on a subset")
        oracle_summary = paired_evaluation(
            test_episodes[: pipeline.oracle_episodes],
            {
                "pratique_habituelle": policies["pratique_habituelle"],
                MAIN: policies[MAIN],
                "oracle_jumeau": oracle(sdpo.horizon_h),
            },
            twin_config,
            seed=pipeline.seed,
        )
    alignment = {
        name: causal_alignment(result.policy, test_episodes, twin_config, horizon_h=sdpo.horizon_h)
        for name, result in trained.items()
    }
    report = {
        "schema": "HOSPITALOS_TWIN_REPORT_2",
        "status": "PROTOTYPE_UNVALIDATED",
        "claim_scope": (
            "contrefactuels du jumeau sous ses hypothèses structurelles ; aucun effet causal "
            "identifié sur un hôpital réel"
        ),
        "runtime": {"python": platform.python_version(), "numpy": np.__version__},
        "inputs_sha256": {"sejours.csv": _digest(stays), "capacite.csv": _digest(capacity)},
        "split": {
            "train_weeks": split,
            "test_weeks": pipeline.test_weeks,
            "unit_count": len(records.units),
        },
        "twin_config": asdict(twin_config),
        "sdpo_config": asdict(sdpo),
        "variants": {name: VARIANTS.get(name, {}) for name in trained},
        "pipeline_config": asdict(pipeline),
        "fidelity_held_out": fidelity_rows,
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
        "oracle_subset": oracle_summary,
        "causal_alignment": alignment,
    }
    (output / "report.json").write_text(json.dumps(report, indent=1) + "\n")
    (output / "report.md").write_text(render(report))
    return report


def _fmt(entry: dict[str, Any]) -> str:
    low, high = entry["delta_ci95"]
    if np.isnan(low):
        return f"{entry['delta_vs_reference']:+.1f}"
    return f"{entry['delta_vs_reference']:+.1f} [{low:+.1f} ; {high:+.1f}]"


def _optional(value: float | None, pattern: str) -> str:
    return "—" if value is None else pattern.format(value)


def render(report: dict[str, Any]) -> str:
    split = report["split"]
    lines = [
        "# Jumeau numérique — hybride RL + SDPO : rapport d'évaluation hors ligne",
        "",
        f"Statut : `{report['status']}`. Portée : {report['claim_scope']}.",
        "",
        f"Découpage temporel : {split['train_weeks']} semaines d'apprentissage (augmentées), "
        f"{split['test_weeks']} semaines de test rejouées à l'identique.",
        "",
        "## Fidélité du jumeau (semaines de test, pratique habituelle)",
        "",
        "| Semaine | MAE recensement (patients/unité-heure) | Erreur relative "
        "| Attente lit observée (h) | Attente lit jumeau (h) |",
        "|---|---|---|---|---|",
    ]
    for row in report["fidelity_held_out"]:
        lines.append(
            f"| {row['week']} | {row['census_mae_per_unit_hour']:.2f} | "
            f"{row['census_relative_mae']:.1%} | "
            f"{_optional(row['observed_mean_bed_wait_h'], '{:.1f}')} | "
            f"{row['twin_mean_bed_wait_h']:.1f} |"
        )
    metrics = ("ed_wait_h", "outliers", "cancellations", "surge_bed_h", "aval_bed_h", "reward")
    for title, key in (
        ("Semaines de test réelles rejouées", "held_out_real_weeks"),
        ("Semaines de test sous stress (augmentation)", "held_out_stressed_weeks"),
        ("Sous-ensemble avec la référence oracle du jumeau", "oracle_subset"),
    ):
        block = report.get(key)
        if not block:
            continue
        lines += [
            "",
            f"## {title} — écarts appariés contre la pratique habituelle "
            f"({block['episodes']} épisodes, IC 95 % bootstrap)",
            "",
            "| Politique | Attente lit (patient-h) | Hébergements | Déprogrammations "
            "| Lits supp. (lit-h) | Aval (lit-h) | Récompense |",
            "|---|---|---|---|---|---|---|",
        ]
        for name, entry in block["policies"].items():
            if name == block["reference"]:
                continue
            lines.append(f"| {name} | " + " | ".join(_fmt(entry[m]) for m in metrics) + " |")
    lines += [
        "",
        "## Alignement contrefactuel (états de test visités en pratique habituelle)",
        "",
        "| Politique | États | Spearman logits/contrefactuel | Top-1 | Regret moyen "
        "| Regret « ne rien faire » | Coût d'apprentissage (heures de branches) |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, block in report["causal_alignment"].items():
        lines.append(
            f"| {name} | {block['states']} | "
            f"{_optional(block['spearman_logits_vs_counterfactual'], '{:.2f}')} | "
            f"{_optional(block['top1_agreement'], '{:.0%}')} | "
            f"{_optional(block['mean_regret_policy'], '{:.2f}')} | "
            f"{_optional(block['mean_regret_no_action'], '{:.2f}')} | "
            f"{report['training'][name]['branch_hours']} |"
        )
    lines += [
        "",
        "Les effets des actions (accélération d'aval, lit supplémentaire, hébergement) sont des "
        "hypothèses du jumeau (`twin_config`), non identifiées par les données de séjour.",
        "",
    ]
    return "\n".join(lines)
