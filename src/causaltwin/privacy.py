"""Pseudonymization and disclosure control, run where the data live (the owner's enclave).

- Identifier columns, the entity column included, become HMAC-SHA256 tokens under a secret
  key. The key is never written to any output.
- Columns that look like direct identifiers (names, e-mails, phone numbers, IBAN, French NIR,
  IP addresses), found by name or by value, are dropped unless the spec declares them as
  identifiers. Detection fails closed: a column the spec uses as a variable and that looks
  like PII stops the build.
- Small cells: categories with fewer than `k_min` rows are merged into `_other`.

Pseudonymized data are still personal data wherever they describe people (GDPR):
pseudonymization reduces exposure, it does not anonymize. Row-level exports leave the
enclave only when the spec allows them explicitly (`allow_row_level_export`).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .spec import TwinSpec
from .table import Table, is_numeric

MIN_KEY_BYTES = 32
KEY_ENV = "CAUSALTWIN_KEY"
DEMO_KEY = b"causaltwin-demo-key-public-never-use-on-real-data!!"
OTHER = "_other"

_NAME_HINTS = re.compile(
    r"(e?mail|phone|telephone|(^|_)tel(_|$)|mobile|first.?name|last.?name|surname|prenom|nom$|^nom|"
    r"full.?name|address|adresse|iban|bic|ssn|nir|secu|birth|naissance|passport|ip.?addr)",
    re.IGNORECASE,
)
_VALUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$"),
    "phone": re.compile(r"^\+?[\d][\d .()-]{7,}\d$"),
    "iban": re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9 ]{11,30}$"),
    "fr_nir": re.compile(r"^[12]\d{2}(0[1-9]|1[0-2])\d{8}(\d{2})?$"),
    "ipv4": re.compile(r"^(\d{1,3}\.){3}\d{1,3}$"),
}


class PrivacyError(ValueError):
    """The build would expose a direct identifier."""


@dataclass(frozen=True)
class PiiFinding:
    column: str
    reason: str
    share: float  # share of sampled non-empty cells matching the reason (1.0 for a name hint)


@dataclass
class PrivacyReport:
    pseudonymized: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    findings: list[PiiFinding] = field(default_factory=list)
    merged_small_cells: dict[str, int] = field(default_factory=dict)
    k_min: int = 5
    demo_key: bool = False
    rows: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pseudonymized_columns": self.pseudonymized,
            "dropped_columns": self.dropped,
            "pii_findings": [f.__dict__ for f in self.findings],
            "merged_small_cells": self.merged_small_cells,
            "k_min": self.k_min,
            "demo_key": self.demo_key,
            "rows": self.rows,
            "statement": (
                "pseudonymized, not anonymized: re-identification risk must be assessed "
                "before any row-level data leaves the owner's environment"
            ),
        }


def load_key(env: str = KEY_ENV) -> bytes:
    """Secret key from an environment variable (at least 32 bytes)."""
    value = os.environ.get(env, "")
    key = value.encode()
    if len(key) < MIN_KEY_BYTES:
        raise PrivacyError(
            f"set {env} to a secret of at least {MIN_KEY_BYTES} bytes (the key never leaves "
            "the enclave and is never written to an output)"
        )
    return key


class Pseudonymizer:
    def __init__(self, key: bytes, namespace: str) -> None:
        if len(key) < MIN_KEY_BYTES:
            raise PrivacyError(f"pseudonymization key shorter than {MIN_KEY_BYTES} bytes")
        self._key = key
        self.namespace = namespace

    def token(self, column: str, value: Any) -> str:
        text = "" if value is None else str(value)
        if text == "":
            return ""
        message = f"{self.namespace}\x1f{column}\x1f{text}".encode()
        digest = hmac.new(self._key, message, hashlib.sha256).hexdigest()
        return f"{column[:3]}_{digest[:16]}"


def detect_pii(table: Table, sample: int = 500, threshold: float = 0.5) -> list[PiiFinding]:
    """Columns that look like direct identifiers, by name or by value."""
    out: list[PiiFinding] = []
    for name, col in table.columns.items():
        if _NAME_HINTS.search(name):
            out.append(PiiFinding(name, "name", 1.0))
            continue
        numeric = is_numeric(col)
        if numeric:  # only a social security number can hide in a numeric column
            cells = [f"{int(v)}" for v in col[:sample] if not np.isnan(v) and float(v).is_integer()]
        else:
            cells = [str(v) for v in col[:sample] if str(v)]
        if not cells:
            continue
        for reason, pattern in _VALUE_PATTERNS.items():
            if numeric and reason != "fr_nir":
                continue
            share = sum(1 for c in cells if _matches(reason, pattern, c)) / len(cells)
            if share >= threshold:
                out.append(PiiFinding(name, reason, round(share, 3)))
                break
    return out


def _matches(reason: str, pattern: re.Pattern[str], cell: str) -> bool:
    if not pattern.match(cell):
        return False
    if reason == "phone":  # at least 9 digits: dates (8 digits) and small codes do not match
        return sum(ch.isdigit() for ch in cell) >= 9
    return True


def merge_small_cells(values: Any, k_min: int) -> tuple[Any, int]:
    """Replace categories with fewer than k_min rows by `_other`; returns the number of
    categories merged."""
    counts = Counter(str(v) for v in values if str(v))
    small = {c for c, n in counts.items() if n < k_min}
    if not small:
        return values, 0
    out = np.array([OTHER if str(v) in small else v for v in values], dtype=object)
    return out, len(small)


def apply_privacy(
    table: Table, spec: TwinSpec, key: bytes, demo_key: bool = False
) -> tuple[Table, PrivacyReport]:
    """Pseudonymize identifiers, drop direct identifiers and merge small categories."""
    policy = spec.privacy
    report = PrivacyReport(k_min=policy.k_min, demo_key=demo_key, rows=table.n_rows)
    used = {v.name for v in spec.variables if v.role not in ("ignore", "id")} | {spec.time}
    identifiers = set(policy.identifiers) | ({spec.entity} if spec.entity else set())
    drop = set(policy.drop)
    if policy.detect_pii:
        report.findings = detect_pii(table)
        for finding in report.findings:
            if finding.column in identifiers or finding.column in drop:
                continue
            if finding.column in used:
                raise PrivacyError(
                    f"column {finding.column!r} looks like a direct identifier "
                    f"({finding.reason}) and is used as a variable: declare it under "
                    "privacy.identifiers, or remove it from the variables"
                )
            drop.add(finding.column)
    present_drop = sorted(d for d in drop if d in table.columns)
    table = table.drop(present_drop)
    report.dropped = present_drop
    pseudo = Pseudonymizer(key, spec.name)
    for name in sorted(identifiers):
        if name not in table.columns:
            continue
        col = table.column(name)
        tokens = np.array([pseudo.token(name, _cell(v)) for v in col], dtype=object)
        table = table.with_column(name, tokens)
        report.pseudonymized.append(name)
    categorical = {v.name for v in spec.variables if v.type == "categorical"}
    for name in sorted(categorical & set(table.columns)):
        col = table.column(name)
        if is_numeric(col):
            continue
        merged, n = merge_small_cells(col, policy.k_min)
        if n:
            table = table.with_column(name, merged)
            report.merged_small_cells[name] = n
    return table, report


def _cell(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value
