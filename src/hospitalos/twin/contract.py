"""Stay-level export contract (E2 level B) and its fail-closed CSV loader.

One row per stay: request time, admission in the hosting unit, optional medical discharge
decision, exit and destination. Free text and direct identifiers are refused by column name;
values are validated row by row and rejected rows are counted by reason, never echoed.

A stay still in progress at extraction time has an empty exit (right-censored). Dropping such
rows would remove exactly the long stays of the last weeks, which are the test weeks.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from hospitalos.hybrid.source_contract import forbidden_column

PROVENANCES: Final = ("urgences", "programme", "transfert")
DESTINATIONS: Final = ("domicile", "smr", "had", "ehpad", "autre_etab", "deces", "autre")
STAY_REQUIRED: Final = (
    "sejour_id",
    "uf_demandee",
    "uf_accueil",
    "provenance",
    "heure_arrivee",
    "heure_admission",
    "heure_sortie",
    "destination",
)
STAY_OPTIONAL: Final = ("heure_decision_sortie",)
CAPACITY_REQUIRED: Final = ("uf", "lits_armes")
PSEUDO_PATTERN: Final = re.compile(r"^[A-Z]-[0-9a-f]{16}$")
CODE_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
MAX_STAY_H: Final = 24 * 365


class ContractError(ValueError):
    """The export cannot be used at all (columns, units, emptiness)."""


@dataclass(frozen=True, slots=True)
class Stay:
    stay_id: str
    unit_requested: str
    unit_admitted: str
    provenance: str
    arrival: dt.datetime
    admission: dt.datetime
    decision: dt.datetime | None
    exit: dt.datetime | None  # None: still present at extraction time (right-censored)
    destination: str


@dataclass(frozen=True, slots=True)
class StayExport:
    stays: tuple[Stay, ...]
    capacity: dict[str, int]
    extraction_end: dt.datetime
    rejected: dict[str, int] = field(default_factory=dict)

    @property
    def censored(self) -> int:
        return sum(1 for s in self.stays if s.exit is None)

    @property
    def units(self) -> tuple[str, ...]:
        return tuple(sorted(self.capacity))


def parse_instant(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone required")
    return parsed.astimezone(dt.UTC)


def _check_columns(header: list[str] | None, required: tuple[str, ...], allowed: set[str]) -> None:
    if not header:
        raise ContractError("empty file or missing header")
    forbidden = [name for name in header if forbidden_column(name)]
    if forbidden:
        raise ContractError(f"{len(forbidden)} forbidden column(s) (identity or free text)")
    missing = [name for name in required if name not in header]
    if missing:
        raise ContractError(f"missing columns: {', '.join(missing)}")
    unknown = [name for name in header if name not in allowed]
    if unknown:
        raise ContractError(f"unexpected columns (minimisation): {', '.join(sorted(unknown))}")


def load_capacity(path: Path) -> dict[str, int]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        _check_columns(list(reader.fieldnames or []), CAPACITY_REQUIRED, set(CAPACITY_REQUIRED))
        capacity: dict[str, int] = {}
        for row in reader:
            unit = row["uf"].strip()
            if not CODE_PATTERN.match(unit) or unit in capacity:
                raise ContractError("invalid or duplicated unit code in capacity table")
            beds = int(row["lits_armes"])
            if not 1 <= beds <= 500:
                raise ContractError("lits_armes must be within [1, 500]")
            capacity[unit] = beds
    if not capacity:
        raise ContractError("capacity table is empty")
    return capacity


def _stay(row: dict[str, str], units: set[str]) -> Stay | str:
    """Return a stay, or the rejection reason (a fixed label, never row content)."""
    values = {key: (row.get(key) or "").strip() for key in (*STAY_REQUIRED, *STAY_OPTIONAL)}
    if any(not values[key] for key in STAY_REQUIRED if key != "heure_sortie"):
        return "champ_obligatoire_vide"
    if not CODE_PATTERN.match(values["sejour_id"]):
        return "identifiant_invalide"
    if values["uf_demandee"] not in units or values["uf_accueil"] not in units:
        return "unite_inconnue"
    if values["provenance"] not in PROVENANCES:
        return "provenance_inconnue"
    if values["destination"] not in DESTINATIONS:
        return "destination_inconnue"
    try:
        arrival = parse_instant(values["heure_arrivee"])
        admission = parse_instant(values["heure_admission"])
        exit_ = parse_instant(values["heure_sortie"]) if values["heure_sortie"] else None
        decision = (
            parse_instant(values["heure_decision_sortie"])
            if values["heure_decision_sortie"]
            else None
        )
    except ValueError:
        return "horodatage_invalide"
    last = exit_ or decision or admission
    if not arrival <= admission <= last or (
        decision is not None and not admission <= decision <= last
    ):
        return "chronologie_incoherente"
    if (last - arrival).total_seconds() > MAX_STAY_H * 3600:
        return "sejour_trop_long"
    return Stay(
        stay_id=values["sejour_id"],
        unit_requested=values["uf_demandee"],
        unit_admitted=values["uf_accueil"],
        provenance=values["provenance"],
        arrival=arrival,
        admission=admission,
        decision=decision,
        exit=exit_,
        destination=values["destination"],
    )


def load_export(
    stays_path: Path, capacity_path: Path, extraction_end: dt.datetime | None = None
) -> StayExport:
    """Load a stay export. `extraction_end` bounds every timestamp; when omitted it is read
    from `extraction.json` next to the stays, else taken as the latest timestamp (lower bound)."""
    capacity = load_capacity(capacity_path)
    sidecar = stays_path.parent / "extraction.json"
    if extraction_end is None and sidecar.exists():
        extraction_end = parse_instant(json.loads(sidecar.read_text())["extraction_end"])
    rejected: Counter[str] = Counter()
    stays: list[Stay] = []
    seen: set[str] = set()
    with stays_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        _check_columns(
            list(reader.fieldnames or []), STAY_REQUIRED, {*STAY_REQUIRED, *STAY_OPTIONAL}
        )
        for row in reader:
            result = _stay(row, set(capacity))
            if isinstance(result, str):
                rejected[result] += 1
            elif result.stay_id in seen:
                rejected["identifiant_duplique"] += 1
            else:
                seen.add(result.stay_id)
                stays.append(result)
    if not stays:
        raise ContractError("no valid stay")
    latest = max(t for s in stays for t in (s.arrival, s.admission, s.decision, s.exit) if t)
    if extraction_end is None:
        extraction_end = latest
    extraction_end = extraction_end.astimezone(dt.UTC)
    kept = [
        s
        for s in stays
        if max(t for t in (s.arrival, s.admission, s.decision, s.exit) if t) <= extraction_end
    ]
    if len(kept) < len(stays):
        rejected["horodatage_posterieur_extraction"] += len(stays) - len(kept)
    kept.sort(key=lambda stay: (stay.arrival, stay.stay_id))
    return StayExport(
        stays=tuple(kept), capacity=capacity, extraction_end=extraction_end, rejected=dict(rejected)
    )


def require_pseudonymized(export: StayExport) -> None:
    """Fail closed: the twin only accepts keyed pseudonyms produced by `pseudonymize`."""
    codes = [s.stay_id for s in export.stays]
    codes += [u for s in export.stays for u in (s.unit_requested, s.unit_admitted)]
    codes += list(export.capacity)
    if not all(PSEUDO_PATTERN.match(code) for code in codes):
        raise ContractError("identifiers are not keyed pseudonyms; run pseudonymize first")


def write_export(export: StayExport, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "sejours.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow((*STAY_REQUIRED, *STAY_OPTIONAL))
        for s in export.stays:
            writer.writerow(
                (
                    s.stay_id,
                    s.unit_requested,
                    s.unit_admitted,
                    s.provenance,
                    s.arrival.isoformat(),
                    s.admission.isoformat(),
                    s.exit.isoformat() if s.exit else "",
                    s.destination,
                    s.decision.isoformat() if s.decision else "",
                )
            )
    with (directory / "capacite.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(CAPACITY_REQUIRED)
        for unit in sorted(export.capacity):
            writer.writerow((unit, export.capacity[unit]))
    (directory / "extraction.json").write_text(
        json.dumps({"extraction_end": export.extraction_end.isoformat()}) + "\n"
    )
