"""End-to-end chain: spec -> data -> privacy -> panel -> experiments -> twin -> reports.

Run it where the data live. The outputs are split by sensitivity:

- `prepared/`: the pseudonymized table. It stays in the owner's environment.
- `twin.json` and `build_report.json` / `.md`: parameters and aggregates only.
- `validation.json` / `.md`: fidelity and refutations, aggregates only.
- `export/`: post-training files, synthetic contexts unless row-level export is allowed.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .env import TwinEnv
from .export import ExportConfig, export_all
from .panel import Panel, build_panel, to_period
from .privacy import PrivacyReport, Pseudonymizer, apply_privacy
from .scm import CausalTwin, ExperimentResult
from .spec import Experiment, TwinSpec
from .table import Table, join, key_text, read_table, write_csv
from .validate import validate

STATUS = "PROTOTYPE_UNVALIDATED"


@dataclass
class Prepared:
    spec: TwinSpec
    table: Table
    panel: Panel
    experiments: list[ExperimentResult]
    privacy: PrivacyReport
    provenance: dict[str, Any]


def load_main(spec: TwinSpec) -> tuple[Table, dict[str, Any]]:
    """Main source joined with every external source; provenance fingerprints."""
    table = read_table(spec.resolve(spec.data), table=spec.table or None)
    provenance: dict[str, Any] = {
        "main": {"rows": table.n_rows, "columns": len(table.names), "sha256": table.fingerprint()}
    }
    for ext in spec.external:
        right = read_table(spec.resolve(ext.path))
        provenance[f"external:{Path(ext.path).name}"] = {
            "rows": right.n_rows,
            "sha256": right.fingerprint(),
        }
        table = join(table, right, ext.on, ext.columns, ext.prefix)
    provenance["notes"] = list(table.notes)
    return table, provenance


def _experiment(
    spec: TwinSpec, x: Experiment, main: Table, panel: Panel, pseudo: Pseudonymizer
) -> ExperimentResult:
    if x.source == "main":
        flag = main.numeric(x.filter_column)
        rows = main.select(np.nan_to_num(flag) != 0)
        entity_col = rows.column(spec.entity) if spec.entity else None  # already pseudonymized
    else:
        rows = read_table(spec.resolve(x.source))
        entity_col = None
        if spec.entity:
            entity_col = np.array(
                [pseudo.token(spec.entity, _cell(v)) for v in rows.column(spec.entity)],
                dtype=object,
            )
    arm_col = rows.numeric(x.assignment or x.action)
    arm = np.where(arm_col == x.treated, 1.0, np.where(arm_col == x.control, 0.0, np.nan))
    ent_index = {e: i for i, e in enumerate(panel.entities)}
    if entity_col is not None:
        rows_e = np.array([ent_index.get(key_text(v), -1) for v in entity_col], dtype=np.int64)
    else:
        rows_e = np.zeros(rows.n_rows, dtype=np.int64)
    if spec.time:
        first = panel.periods[0]
        rows_t = np.array(
            [to_period(v, spec.freq) - first for v in rows.column(spec.time)], dtype=np.int64
        )
    else:
        rows_t = np.zeros(rows.n_rows, dtype=np.int64)
    if x.outcome in rows.columns:
        y = rows.numeric(x.outcome)
    else:
        valid = (rows_e >= 0) & (rows_t >= 0) & (rows_t < panel.T)
        y = np.full(rows.n_rows, np.nan)
        y[valid] = panel.values[x.outcome][rows_e[valid], rows_t[valid]]
    ok = ~np.isnan(arm) & ~np.isnan(y) & (rows_e >= 0) & (rows_t >= 0) & (rows_t < panel.T)
    return ExperimentResult.from_rows(x, rows_e[ok], rows_t[ok], arm[ok], y[ok])


def _cell(v: Any) -> Any:
    return int(v) if isinstance(v, float) and v.is_integer() else v


def prepare(spec: TwinSpec, key: bytes, demo_key: bool = False) -> Prepared:
    table, provenance = load_main(spec)
    table, privacy = apply_privacy(table, spec, key, demo_key)
    panel = build_panel(table, spec)
    pseudo = Pseudonymizer(key, spec.name)
    experiments = [_experiment(spec, x, table, panel, pseudo) for x in spec.experiments]
    return Prepared(spec, table, panel, experiments, privacy, provenance)


def build(
    prepared: Prepared, workdir: Path, ridge: float = 1e-4
) -> tuple[CausalTwin, dict[str, Any]]:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "prepared").mkdir(exist_ok=True)
    write_csv(prepared.table, workdir / "prepared" / "table_pseudonymized.csv")
    twin = CausalTwin.fit(prepared.spec, prepared.panel, prepared.experiments, ridge)
    (workdir / "twin.json").write_text(json.dumps(twin.to_dict(), indent=2, default=_json))
    report = {
        "status": STATUS,
        "spec": prepared.spec.name,
        "provenance": prepared.provenance,
        "privacy": prepared.privacy.to_dict(),
        "panel": prepared.panel.summary(),
        "experiments": twin.experiments,
        "identification": [i.to_dict() for i in twin.identification],
        "equations": twin.equations_table(),
        "default_graph": prepared.spec.default_graph,
        "notes": twin.notes,
    }
    (workdir / "build_report.json").write_text(json.dumps(report, indent=2, default=_json))
    (workdir / "build_report.md").write_text(render_build(report))
    return twin, report


def _json(x: Any) -> Any:
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, np.ndarray):
        return x.tolist()
    return str(x)


def render_build(report: Mapping[str, Any]) -> str:
    panel = report["panel"]
    privacy = report["privacy"]
    lines = [
        f"# Jumeau causal « {report['spec']} » : construction",
        "",
        f"Statut : `{report['status']}`.",
        "",
        f"- Panel : {panel['entities']} entités × {panel['periods']} périodes ({panel['freq']}), "
        f"de {panel['first_period']} à {panel['last_period']}.",
        f"- Confidentialité : colonnes pseudonymisées {privacy['pseudonymized_columns']}, "
        f"supprimées {privacy['dropped_columns']}, petites cellules fusionnées "
        f"{privacy['merged_small_cells'] or 'aucune'}"
        + (" ; **clé de démonstration publique**" if privacy["demo_key"] else "")
        + ".",
    ]
    for note in report["provenance"].get("notes", []):
        lines.append(f"- {note}")
    if report["default_graph"]:
        lines.append("- **Graphe par défaut, non revu.**")
    lines += [
        "",
        "## Identification des effets",
        "",
        "| Arête | Identification | Estimation | Erreur type | Observationnel | Confondeurs |",
        "|---|---|---|---|---|---|",
    ]
    for i in report["identification"]:
        lines.append(
            f"| {i['edge']} | {i['identification']} | {i['estimate']:.4g} | {i['se']:.3g} | "
            f"{i['observational_estimate']:.4g} | {', '.join(i['confounders']) or '—'} |"
        )
    if report["experiments"]:
        lines += [
            "",
            "## Expériences",
            "",
            "| Nom | Action → résultat | Effet | IC 95 % | n traité / témoin |",
            "|---|---|---|---|---|",
        ]
        for x in report["experiments"]:
            lo, hi = x["ci95"]
            lines.append(
                f"| {x['name']} | {x['action']} → {x['outcome']} | {x['ate']:.4g} | "
                f"[{lo:.4g} ; {hi:.4g}] | {x['n_treated']} / {x['n_control']} |"
            )
    lines += [
        "",
        "## Équations",
        "",
        "| Cible | Parent | Coefficient | Erreur type | Identification |",
        "|---|---|---|---|---|",
    ]
    for row in report["equations"]:
        lines.append(
            f"| {row['target']} | {row['parent']} | {row['coef']:.4g} | {row['se']:.3g} | "
            f"{row['identification']} |"
        )
    for note in report["notes"]:
        lines.append(f"\n> {note}")
    return "\n".join(lines) + "\n"


def run_validation(prepared: Prepared, workdir: Path, repeats: int = 5) -> dict[str, Any]:
    report = validate(prepared.spec, prepared.panel, prepared.experiments, repeats=repeats)
    report["status"] = STATUS
    (workdir / "validation.json").write_text(json.dumps(report, indent=2, default=_json))
    (workdir / "validation.md").write_text(render_validation(report))
    return report


def render_validation(report: Mapping[str, Any]) -> str:
    lines = ["# Validation du jumeau causal", "", f"Statut : `{report['status']}`.", ""]
    h = report["holdout"]
    if "skipped" in h:
        lines.append(f"Validation temporelle : non faite ({h['skipped']}).")
    else:
        lines += [
            f"## Validation temporelle (coupure {h['cutoff_period']}, "
            f"{h['test_periods']} périodes de test)",
            "",
            "| Cible | EAM à un pas | Meilleure référence naïve | Compétence | "
            "EAM simulation libre | Passe |",
            "|---|---|---|---|---|---|",
        ]
        for t, r in h["targets"].items():
            best = min(v for v in r["reference_mae"].values())
            skill = r["skill_vs_best_reference"]
            lines.append(
                f"| {t} | {r['one_step_mae']:.4g} | {best:.4g} | "
                f"{'—' if skill is None else f'{skill:+.2f}'} | {r['free_simulation_mae']:.4g} | "
                f"{'oui' if r['passes'] else 'non'} |"
            )
    if report["refutations"]:
        lines += [
            "",
            "## Réfutations (estimations observationnelles)",
            "",
            "| Arête | Estimation | Placebo | Cause commune aléatoire | É.-t. sous-échantillons |",
            "|---|---|---|---|---|",
        ]
        for r in report["refutations"]:
            sd = r["subset_sd"]
            lines.append(
                f"| {r['edge']} | {r['estimate']:.4g} ± {r['se']:.3g} | {r['placebo_mean']:.3g} "
                f"({'passe' if r['placebo_passes'] else 'échoue'}) | "
                f"{r['random_common_cause_estimate']:.4g} "
                f"({'passe' if r['random_common_cause_passes'] else 'échoue'}) | "
                f"{'—' if sd is None else f'{sd:.3g}'} |"
            )
    if report["experiments_vs_observation"]:
        lines += [
            "",
            "## Expériences contre observation",
            "",
            "| Arête | Observationnel | Expérimental | z | Confusion |",
            "|---|---|---|---|---|",
        ]
        for c in report["experiments_vs_observation"]:
            if "z" not in c:
                continue
            lines.append(
                f"| {c['edge']} | {c['observational']:.4g} | {c['experimental']:.4g} | "
                f"{c['z']:+.1f} | {'signalée' if c['confounding_flag'] else 'non'} |"
            )
    if report["warnings"]:
        lines += ["", "## Alertes", ""] + [f"- {w}" for w in report["warnings"]]
    return "\n".join(lines) + "\n"


def make_env(
    twin: CausalTwin, panel: Panel, config: ExportConfig, horizon: int | None = None
) -> TwinEnv:
    """Replay environment when row-level export is allowed, augmented otherwise."""
    mode = "replay" if config.row_level else "augmented"
    h = horizon if horizon is not None else config.horizon
    if not twin.spec.time:
        h = 1
    h = min(
        h, max(panel.T - twin.max_lag - (0 if mode == "replay" else max(7, 2 * twin.max_lag)), 1)
    )
    return TwinEnv(
        twin, panel, horizon=h, mode=mode, noise="gaussian", lang=config.lang, seed=config.seed
    )


def run_export(
    prepared: Prepared,
    twin: CausalTwin,
    workdir: Path,
    build_report: Mapping[str, Any],
    validation: Mapping[str, Any] | None,
    config: ExportConfig,
) -> dict[str, Any]:
    if config.row_level and not prepared.spec.privacy.allow_row_level_export:
        raise PermissionError("row-level export is not allowed by the spec privacy section")
    env = make_env(twin, prepared.panel, config)
    effective = ExportConfig(**{**config.__dict__, "horizon": env.horizon})
    return export_all(workdir / "export", env, build_report, validation, effective)
