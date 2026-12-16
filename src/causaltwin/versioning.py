"""Versions of a twin: lineage, drift between refreshes, staleness.

Each build registers `versions/<n>-<hash>/` (the twin and its build report) and appends to
`versions/index.json`: version number, content hash, parent hash, creation time (UTC),
data fingerprint, last period. A refresh rebuilds the twin on new data and compares it
with the previous version:

- each identified effect: change in units of the combined standard error
  (z = (new - old) / sqrt(se_old^2 + se_new^2)) and change of identification label;
- each equation coefficient: the same z;
- data: new periods, new fingerprint.

An effect whose |z| exceeds the threshold, or whose identification label changed, is
flagged; agents trained on the previous version may have learned a stale effect.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

STATUS = "PROTOTYPE_UNVALIDATED"


def content_hash(twin: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(twin, sort_keys=True, default=str).encode()).hexdigest()


def load_index(workdir: Path) -> list[dict[str, Any]]:
    path = workdir / "versions" / "index.json"
    if not path.exists():
        return []
    data: list[dict[str, Any]] = json.loads(path.read_text())
    return data


def register(workdir: Path, twin: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """Store a new version (or return the latest one if the twin did not change)."""
    index = load_index(workdir)
    digest = content_hash(twin)
    if index and index[-1]["hash"] == digest:
        return index[-1]
    number = len(index) + 1
    folder = workdir / "versions" / f"{number:04d}-{digest[:12]}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "twin.json").write_text(json.dumps(twin, indent=2, default=str))
    (folder / "build_report.json").write_text(json.dumps(report, indent=2, default=str))
    panel = report.get("panel", {})
    entry = {
        "version": number,
        "hash": digest,
        "parent": index[-1]["hash"] if index else None,
        "created_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "data_sha256": (report.get("provenance") or {}).get("main", {}).get("sha256"),
        "last_period": panel.get("last_period"),
        "periods": panel.get("periods"),
        "entities": panel.get("entities"),
        "folder": folder.name,
    }
    index.append(entry)
    (workdir / "versions" / "index.json").write_text(json.dumps(index, indent=2))
    return entry


def load_version(workdir: Path, entry: Mapping[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (workdir / "versions" / str(entry["folder"]) / "twin.json").read_text()
    )
    return data


def _z(old: float, new: float, se_old: float, se_new: float) -> float | None:
    scale = math.sqrt(max(se_old, 0.0) ** 2 + max(se_new, 0.0) ** 2)
    if not math.isfinite(scale) or scale == 0:
        return None
    return (new - old) / scale


def drift(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    old_entry: Mapping[str, Any] | None = None,
    new_entry: Mapping[str, Any] | None = None,
    threshold: float = 3.0,
) -> dict[str, Any]:
    """Changes between two serialized twins (`CausalTwin.to_dict`)."""
    effects: list[dict[str, Any]] = []
    before = {i["edge"]: i for i in old.get("identification", [])}
    for i in new.get("identification", []):
        prev = before.get(i["edge"])
        if prev is None:
            effects.append({"edge": i["edge"], "change": "new effect", "flag": True})
            continue
        z = _z(prev["estimate"], i["estimate"], prev["se"], i["se"])
        label_changed = prev["identification"] != i["identification"]
        effects.append(
            {
                "edge": i["edge"],
                "old": prev["estimate"],
                "new": i["estimate"],
                "z": z,
                "old_identification": prev["identification"],
                "new_identification": i["identification"],
                "flag": label_changed or (z is not None and abs(z) > threshold),
            }
        )
    for edge in set(before) - {i["edge"] for i in new.get("identification", [])}:
        effects.append({"edge": edge, "change": "effect removed", "flag": True})
    coefficients: list[dict[str, Any]] = []
    for target, eq in new.get("equations", {}).items():
        prev_eq = old.get("equations", {}).get(target)
        if prev_eq is None:
            continue
        prev = {json.dumps(f, sort_keys=True): j for j, f in enumerate(prev_eq["features"])}
        for j, f in enumerate(eq["features"]):
            k = prev.get(json.dumps(f, sort_keys=True))
            if k is None:
                continue
            z = _z(
                prev_eq["coef"][k],
                eq["coef"][j],
                _num(prev_eq["se"][k]),
                _num(eq["se"][j]),
            )
            coefficients.append(
                {
                    "target": target,
                    "feature": f,
                    "old": prev_eq["coef"][k],
                    "new": eq["coef"][j],
                    "z": z,
                }
            )
    flagged = [e for e in effects if e["flag"]]
    zs = [abs(c["z"]) for c in coefficients if c["z"] is not None]
    data: dict[str, Any] = {}
    if old_entry and new_entry:
        data = {
            "old_version": old_entry.get("version"),
            "new_version": new_entry.get("version"),
            "old_last_period": old_entry.get("last_period"),
            "new_last_period": new_entry.get("last_period"),
            "new_periods": (new_entry.get("periods") or 0) - (old_entry.get("periods") or 0),
            "data_changed": old_entry.get("data_sha256") != new_entry.get("data_sha256"),
        }
    return {
        "status": STATUS,
        "threshold_z": threshold,
        "data": data,
        "effects": effects,
        "flagged_effects": [e["edge"] for e in flagged],
        "max_abs_coefficient_z": max(zs) if zs else None,
        "drift": bool(flagged),
    }


def _num(x: Any) -> float:
    return float("inf") if x is None else float(x)


def render_drift(report: Mapping[str, Any]) -> str:
    lines = ["# Dérive du jumeau entre deux versions", "", f"Statut : `{report['status']}`.", ""]
    d = report.get("data") or {}
    if d:
        lines.append(
            f"Version {d['old_version']} → {d['new_version']} ; dernière période "
            f"{d['old_last_period']} → {d['new_last_period']} ({d['new_periods']:+d} périodes) ; "
            f"données {'modifiées' if d['data_changed'] else 'inchangées'}."
        )
        lines.append("")
    lines += [
        f"Seuil : |z| > {report['threshold_z']:g} ou changement d'identification.",
        "",
        "| Effet | Ancien | Nouveau | z | Identification | Signalé |",
        "|---|---|---|---|---|---|",
    ]
    for e in report["effects"]:
        if "change" in e:
            lines.append(f"| {e['edge']} | — | — | — | {e['change']} | oui |")
            continue
        z = "—" if e["z"] is None else f"{e['z']:+.2f}"
        ident = e["old_identification"]
        if e["new_identification"] != ident:
            ident += f" → {e['new_identification']}"
        lines.append(
            f"| {e['edge']} | {e['old']:.4g} | {e['new']:.4g} | {z} | {ident} | "
            f"{'oui' if e['flag'] else 'non'} |"
        )
    verdict = "dérive signalée" if report["drift"] else "pas de dérive signalée"
    lines += ["", f"Conclusion : {verdict}."]
    return "\n".join(lines) + "\n"
