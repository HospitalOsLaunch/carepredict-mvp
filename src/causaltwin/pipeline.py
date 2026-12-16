"""End-to-end chain: spec -> data -> privacy -> panel -> experiments -> twin -> reports.

Run it where the data live. The outputs are split by sensitivity:

- `prepared/`: the pseudonymized, minimized table. It stays in the owner's environment.
- `private/`: lookup tables reversing the aliases and masks. Enclave only.
- `twin.json` and `build_report.json` / `.md`: parameters and aggregates only.
- `versions/`: every build, with its lineage (`versioning.py`).
- `validation.json` / `.md`: fidelity and refutations, aggregates only.
- `export/`: post-training files, synthetic contexts unless row-level export is allowed,
  written only after the disclosure audit passes (`audit.py`).

Order of the privacy steps in `prepare`: direct identifiers dropped, identifiers
pseudonymized, small cells merged, category labels aliased, unused columns removed,
sensitive magnitudes masked, panel built (period labels shifted), experiments read, then
internal names replaced by their aliases.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np

from .audit import audit_exports, prerequisites, require
from .dynamics import EventTwinEnv
from .env import TwinEnv
from .export import ExportConfig, export_all
from .panel import Panel, build_panel, modelled_variables, to_period
from .privacy import (
    Enclave,
    PrivacyError,
    PrivacyReport,
    Pseudonymizer,
    apply_mask,
    apply_privacy,
    internal_names,
    mask_factors,
    mask_spec,
    period_offset,
    public_names,
    rename_spec,
)
from .scm import CausalTwin, ExperimentResult
from .spec import Experiment, TwinSpec
from .systems import SystemsEnv
from .table import Table, join, key_text, read_table, write_csv
from .validate import validate
from .versioning import register

STATUS = "PROTOTYPE_UNVALIDATED"


@dataclass
class Prepared:
    spec: TwinSpec
    table: Table
    panel: Panel
    experiments: list[ExperimentResult]
    privacy: PrivacyReport
    provenance: dict[str, Any]
    enclave: Enclave = field(default_factory=Enclave)  # in memory, never exported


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
    spec: TwinSpec,
    raw: Experiment,
    x: Experiment,
    main: Table,
    panel: Panel,
    pseudo: Pseudonymizer,
    factors: Mapping[str, float],
) -> ExperimentResult:
    """`raw` holds the levels in data units (to read the arms), `x` in model units."""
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
    column = x.assignment or x.action
    arm_col = rows.numeric(column)
    if x.source == "main":  # the main table is masked: back to data units
        arm_col = arm_col / factors.get(column, 1.0)
    arm = np.where(
        np.isclose(arm_col, raw.treated),
        1.0,
        np.where(np.isclose(arm_col, raw.control), 0.0, np.nan),
    )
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
        if x.source != "main":
            y = y * factors.get(x.outcome, 1.0)
    else:
        valid = (rows_e >= 0) & (rows_t >= 0) & (rows_t < panel.T)
        y = np.full(rows.n_rows, np.nan)
        y[valid] = panel.values[x.outcome][rows_e[valid], rows_t[valid]]
    ok = ~np.isnan(arm) & ~np.isnan(y) & (rows_e >= 0) & (rows_t >= 0) & (rows_t < panel.T)
    return ExperimentResult.from_rows(x, rows_e[ok], rows_t[ok], arm[ok], y[ok])


def _cell(v: Any) -> Any:
    return int(v) if isinstance(v, float) and v.is_integer() else v


def minimal_columns(spec: TwinSpec) -> set[str]:
    """Columns the twin needs: entity, time, modelled variables, experiment flags."""
    keep = {spec.entity, spec.time, *modelled_variables(spec)}
    for x in spec.experiments:
        if x.source == "main":
            keep |= {x.filter_column, x.assignment}
    return {k for k in keep if k}


def _window(
    panel: Panel, experiments: Sequence[ExperimentResult], periods: int
) -> tuple[Panel, list[ExperimentResult]]:
    """Keep the last `periods` periods (rolling refresh); experiments are re-indexed."""
    start = max(panel.T - periods, 0)
    out = []
    for x in experiments:
        keep = x.rows_t >= start
        try:
            out.append(
                ExperimentResult.from_rows(
                    x.spec, x.rows_e[keep], x.rows_t[keep] - start, x.arm[keep], x.outcome[keep]
                )
            )
        except ValueError:
            continue
    return panel.window(start, panel.T), out


def prepare(
    spec: TwinSpec, key: bytes, demo_key: bool = False, window: int | None = None
) -> Prepared:
    """Data -> privacy -> panel -> experiments, in the owner's environment."""
    if demo_key and not spec.privacy.synthetic_data:
        raise PrivacyError(
            "the public demonstration key is accepted only for data declared synthetic "
            "(privacy.synthetic_data: true); set CAUSALTWIN_KEY for real data"
        )
    table, provenance = load_main(spec)
    table, privacy = apply_privacy(table, spec, key, demo_key)
    keep = minimal_columns(spec)
    present = [c for c in table.names if c in keep]
    privacy.kept_columns = len(present)
    privacy.minimized_columns = len(table.names) - len(present)
    table = Table({c: table.column(c) for c in present}, table.source, table.notes)
    factors = mask_factors(table, spec.privacy.mask)
    table = apply_mask(table, factors)
    model_spec, reward_factor = mask_spec(spec, factors, table)
    privacy.masked = sorted(factors)
    panel = build_panel(table, model_spec)
    offset = period_offset(key, spec.name, spec.freq, spec.privacy.shift_periods)
    if spec.time and offset:
        panel = replace(panel, offset=offset)
        privacy.shifted_periods = spec.privacy.shift_periods
    pseudo = Pseudonymizer(key, spec.name)
    experiments = [
        _experiment(model_spec, raw, x, table, panel, pseudo, factors)
        for raw, x in zip(spec.experiments, model_spec.experiments, strict=True)
    ]
    if window:
        panel, experiments = _window(panel, experiments, window)
    mapping = public_names(spec)
    public = rename_spec(model_spec)
    if mapping:
        table = table.rename(mapping)
        panel = replace(
            panel,
            values={mapping.get(k, k): v for k, v in panel.values.items()},
            categories={mapping.get(k, k): v for k, v in panel.categories.items()},
        )
        privacy.rename(mapping)
    privacy.aliased_names = len(mapping) + int(bool(spec.privacy.public_name))
    by_name = {x.name: x for x in public.experiments}
    experiments = [
        replace(x, spec=by_name[mapping.get(x.spec.name, x.spec.name)]) for x in experiments
    ]
    enclave = Enclave(
        tokens=privacy.raw_tokens | internal_names(spec),
        factors=factors,
        reward_factor=reward_factor,
        offset=offset if spec.time else 0,
        category_maps=privacy.category_maps,
        aliases=mapping,
    )
    return Prepared(public, table, panel, experiments, privacy, provenance, enclave)


def write_private(path: Path, text: str) -> None:
    """Write an enclave-only file: directory 0700, file 0600 (owner only), from the moment
    it exists (never readable by others, even briefly)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)  # an existing file keeps its mode through os.open
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def build(
    prepared: Prepared, workdir: Path, ridge: float = 1e-4
) -> tuple[CausalTwin, dict[str, Any]]:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "prepared").mkdir(exist_ok=True)
    write_csv(prepared.table, workdir / "prepared" / "table_pseudonymized.csv")
    write_private(
        workdir / "private" / "owner_lookup.json",
        json.dumps(prepared.enclave.owner_file(), indent=2, ensure_ascii=False),
    )
    twin = CausalTwin.fit(prepared.spec, prepared.panel, prepared.experiments, ridge)
    twin_dict = twin.to_dict()
    (workdir / "twin.json").write_text(json.dumps(twin_dict, indent=2, default=_json))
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
    report["version"] = register(
        workdir,
        json.loads(json.dumps(twin_dict, default=_json)),
        json.loads(json.dumps(report, default=_json)),
    )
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
        f"- Remplacement des données sensibles : variables masquées "
        f"{privacy.get('masked_variables') or 'aucune'}, catégories aliasées "
        f"{privacy.get('aliased_categories') or 'aucune'}, noms aliasés "
        f"{privacy.get('aliased_names', 0)}, décalage des périodes "
        f"{privacy.get('shifted_periods') or 'aucun'} ; minimisation : "
        f"{privacy.get('data_minimization', {}).get('removed_columns', 0)} colonne(s) retirée(s).",
    ]
    version = report.get("version")
    if version:
        lines.append(f"- Version {version['version']} (empreinte {version['hash'][:12]}).")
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


def make_envs(
    twin: CausalTwin, panel: Panel, config: ExportConfig, horizon: int | None = None
) -> list[TwinEnv]:
    """Historical environment first, then one per selected scenario. Replay when
    row-level export is allowed (no scenarios then), augmented otherwise."""
    mode = "replay" if config.row_level else "augmented"
    h = horizon if horizon is not None else config.horizon
    if not twin.spec.time:
        h = 1
    h = min(
        h, max(panel.T - twin.max_lag - (0 if mode == "replay" else max(7, 2 * twin.max_lag)), 1)
    )
    common: dict[str, Any] = {
        "horizon": h,
        "mode": mode,
        "noise": "gaussian",
        "lang": config.lang,
        "seed": config.seed,
    }
    kind: type[TwinEnv] = TwinEnv
    if twin.spec.systems:
        kind = SystemsEnv
    elif any(
        x.active
        for x in (twin.spec.dynamics, twin.spec.governance, twin.spec.multiagent, twin.spec.checks)
    ):
        kind = EventTwinEnv
    if mode == "replay":
        return [kind(twin, panel, **common)]
    common["anchor"] = config.anchor
    common["driver_jitter"] = config.driver_jitter
    envs = [kind(twin, panel, **common)]
    wanted = config.scenarios
    for sc in twin.spec.scenarios:
        if sc.name == "historical" or (wanted is not None and sc.name not in wanted):
            continue
        envs.append(kind(twin, panel, scenario=sc, **common))
    unknown = set(wanted or ()) - {sc.name for sc in twin.spec.scenarios} - {"historical"}
    if unknown:
        raise ValueError(f"unknown scenarios {sorted(unknown)}")
    return envs


def make_env(
    twin: CausalTwin, panel: Panel, config: ExportConfig, horizon: int | None = None
) -> TwinEnv:
    return make_envs(twin, panel, config, horizon)[0]


def run_export(
    prepared: Prepared,
    twin: CausalTwin,
    workdir: Path,
    build_report: Mapping[str, Any],
    validation: Mapping[str, Any] | None,
    config: ExportConfig,
) -> dict[str, Any]:
    """Prerequisites, generation, disclosure audit, then writing (fail-closed)."""
    spec = prepared.spec
    if config.row_level and not spec.privacy.allow_row_level_export:
        raise PermissionError("row-level export is not allowed by the spec privacy section")
    require(prerequisites(spec, prepared.privacy, config.row_level, config.anchor))
    envs = make_envs(twin, prepared.panel, config)
    effective = replace(config, horizon=envs[0].horizon)

    def guard(
        records: Mapping[str, Sequence[Any]], rows: Sequence[Mapping[str, float]]
    ) -> dict[str, Any]:
        try:
            return audit_exports(
                records,
                prepared.enclave,
                spec,
                prepared.panel,
                rows,
                config.row_level,
                config.seed,
            )
        except PrivacyError as exc:
            (workdir / "privacy_audit_failed.json").write_text(
                json.dumps(exc.report or {"error": str(exc)}, indent=2, default=str)
            )
            raise

    def checklist(audit: Mapping[str, Any] | None) -> dict[str, Any]:
        return prerequisites(spec, prepared.privacy, config.row_level, config.anchor, audit)

    return export_all(
        workdir / "export", envs, build_report, validation, effective, guard, checklist
    )
