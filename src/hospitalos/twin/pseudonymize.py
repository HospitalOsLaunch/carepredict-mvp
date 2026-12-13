"""Keyed pseudonymization of a stay export, run inside the partner enclave.

- Identifiers (stay, unit) become HMAC-SHA256 tokens under a secret key that never leaves
  the enclave and is never written to any output.
- Every timestamp is floored to the hour and shifted by one secret whole number of weeks per
  site: weekday and hour-of-day patterns survive, calendar dates do not.
- Destinations with fewer than k stays are merged into `autre`; units with fewer than k stays
  are removed with their stays.

Pseudonymized data remain personal health data under the GDPR: this step reduces exposure,
it does not anonymize. Processing stays within the partner framework (MR-004 or authorization).

Threat model, stated plainly: the date shift is one secret offset per site, because the twin
needs the relative timeline of concurrent stays. Anyone who knows the true date of a single
stay (their own, a public event) recovers the offset for the whole site. The shift protects
against casual reading; access control and the enclave are the actual protection.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .contract import StayExport

MIN_KEY_BYTES = 32
KEY_ENV = "HOSPITALOS_PSEUDO_KEY_FILE"


@dataclass(frozen=True, slots=True)
class PseudonymizationPolicy:
    k_min: int = 5
    max_shift_weeks: int = 26

    def __post_init__(self) -> None:
        if self.k_min < 2 or not 1 <= self.max_shift_weeks <= 520:
            raise ValueError("k_min >= 2 and max_shift_weeks within [1, 520] required")


def load_key(path: Path | None = None) -> bytes:
    source = path or (Path(os.environ[KEY_ENV]) if KEY_ENV in os.environ else None)
    if source is None:
        raise ValueError(f"key file required (argument or {KEY_ENV})")
    key = source.read_bytes().rstrip(b"\r\n")  # keep every other byte of a binary key
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"pseudonymization key must hold at least {MIN_KEY_BYTES} bytes")
    return key


def floor_hour(value: dt.datetime) -> dt.datetime:
    return value.replace(minute=0, second=0, microsecond=0)


class Pseudonymizer:
    def __init__(self, key: bytes, site_label: str, policy: PseudonymizationPolicy) -> None:
        if len(key) < MIN_KEY_BYTES:
            raise ValueError("key too short")
        if not site_label:
            raise ValueError("site_label required")
        self._key = key
        self._site = site_label
        self.policy = policy

    def _digest(self, *parts: str) -> bytes:
        message = json.dumps([self._site, *parts], ensure_ascii=False).encode()  # unambiguous
        return hmac.new(self._key, message, hashlib.sha256).digest()

    def token(self, prefix: str, kind: str, value: str) -> str:
        return f"{prefix}-{self._digest(kind, value).hex()[:16]}"

    @property
    def _shift(self) -> dt.timedelta:
        span = 2 * self.policy.max_shift_weeks + 1
        weeks = int.from_bytes(self._digest("date-shift")[:8], "big") % span
        return dt.timedelta(weeks=weeks - self.policy.max_shift_weeks)

    def _time(self, value: dt.datetime) -> dt.datetime:
        return floor_hour(value) + self._shift

    def apply(self, export: StayExport) -> tuple[StayExport, dict[str, Any]]:
        k = self.policy.k_min
        unit_count: Counter[str] = Counter()
        for stay in export.stays:
            unit_count.update({stay.unit_requested, stay.unit_admitted})
        kept_units = {unit for unit in export.capacity if unit_count[unit] >= k}
        stays = [
            s
            for s in export.stays
            if s.unit_requested in kept_units and s.unit_admitted in kept_units
        ]
        destination_count = Counter(s.destination for s in stays)
        rare = {name for name, count in destination_count.items() if count < k}
        units = {unit: self.token("U", "unit", unit) for unit in kept_units}
        output = []
        for stay in stays:
            decision = self._time(stay.decision) if stay.decision else None
            output.append(
                replace(
                    stay,
                    stay_id=self.token("S", "stay", stay.stay_id),
                    unit_requested=units[stay.unit_requested],
                    unit_admitted=units[stay.unit_admitted],
                    arrival=self._time(stay.arrival),
                    admission=self._time(stay.admission),
                    decision=decision,
                    exit=self._time(stay.exit) if stay.exit else None,
                    destination="autre" if stay.destination in rare else stay.destination,
                )
            )
        if len({s.stay_id for s in output}) != len(output):
            raise RuntimeError("pseudonym collision; use a different key")
        output.sort(key=lambda s: (s.arrival, s.stay_id))
        result = StayExport(
            stays=tuple(output),
            capacity={units[u]: beds for u, beds in export.capacity.items() if u in kept_units},
            extraction_end=self._time(export.extraction_end),
        )
        report = {
            "schema": "HOSPITALOS_TWIN_PSEUDONYMIZATION_1",
            "method": "HMAC-SHA256 tokens; hourly floor; secret per-site whole-week date shift",
            "legal_status": "pseudonymized personal data (not anonymous)",
            "k_min": k,
            "max_shift_weeks": self.policy.max_shift_weeks,
            "rows_valid_in": len(export.stays),
            "rows_rejected_at_load": export.rejected,
            "rows_out": len(output),
            "rows_censored_in_progress": result.censored,
            "units_in": len(export.capacity),
            "units_removed_below_k": len(export.capacity) - len(kept_units),
            "rows_removed_with_units": len(export.stays) - len(stays),
            "destinations_merged_below_k": len(rare),
            "rows_destination_merged": sum(destination_count[name] for name in rare),
        }
        return result, report
