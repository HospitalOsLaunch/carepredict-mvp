"""Disclosure audit of the exports and prerequisite checklist, run before anything is written.

The audit fails closed (`PrivacyError`) when an export would contain:

- a raw identifier (entity or declared identifier, before pseudonymization), a raw label of
  an aliased category, or an internal name replaced by an alias;
- a direct identifier pattern (e-mail, phone number, IBAN, French NIR, IPv4 address);
- synthetic rows that copy real rows: the distance to the closest real record (DCR) is
  computed on standardized variables; a share of exact copies above
  `privacy.max_copy_share` (and above twice the duplicate share of the real data) fails.

Findings never repeat the sensitive value: they name the file, the record and a hash.

`prerequisites` lists the checks a data owner signs off before data leave the enclave:
key, PII scan, pseudonymization, minimization, replacement of sensitive data, row-level
permission, history anchor, graph review, export audit.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .panel import Panel
from .privacy import Enclave, PrivacyError, PrivacyReport
from .spec import TwinSpec

_WORD = re.compile(r"[\w@.+-]+", re.UNICODE)
_TEXT_PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(r"(?<![\w.])(?:\+33 ?|0)[1-9](?:[ .-]?\d{2}){4}(?![\w.])|\+\d{10,14}\b"),
    "iban": re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}\b"),
    "fr_nir": re.compile(r"(?<![\d.])[12]\d{2}(?:0[1-9]|1[0-2])\d{8}(?:\d{2})?(?![\d.])"),
    "ipv4": re.compile(
        r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])"
    ),
}
MAX_FINDINGS = 50


def _strings(item: Any) -> Iterator[str]:
    if isinstance(item, str):
        yield item
    elif isinstance(item, Mapping):
        for k, v in item.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(item, list | tuple):
        for v in item:
            yield from _strings(v)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def sensitive_tokens(tokens: set[str]) -> tuple[set[str], list[str], int]:
    """Single-word tokens (case-folded), multi-word tokens, and the count of tokens too weak
    to search (fewer than 3 characters, or numbers of fewer than 6 digits)."""
    single, multi, weak = set(), [], 0
    for t in tokens:
        t = t.strip()
        if not t:
            continue
        if t.replace(".", "").isdigit():
            if len(t) < 6:
                weak += 1
                continue
        elif len(t) < 3:
            weak += 1
            continue
        if _WORD.fullmatch(t):
            single.add(t.casefold())
        else:
            multi.append(t.casefold())
    return single, multi, weak


def scan(records: Mapping[str, Sequence[Any]], tokens: set[str]) -> dict[str, Any]:
    """Identifier and PII findings in every string (keys included) of every record."""
    single, multi, weak = sensitive_tokens(tokens)
    # one compiled pass finds whether a string holds any multi-word token; the exact
    # per-token check runs only on the (rare) strings that do: the same findings, without
    # testing every token against every string
    prefilter = re.compile("|".join(map(re.escape, sorted(set(multi))))) if multi else None
    findings: list[dict[str, Any]] = []
    scanned = 0
    for name, items in records.items():
        for i, item in enumerate(items):
            for text in _strings(item):
                scanned += 1
                if len(findings) >= MAX_FINDINGS:
                    break
                for kind, pattern in _TEXT_PATTERNS.items():
                    m = pattern.search(text)
                    if m:
                        findings.append(
                            {"file": name, "record": i, "kind": kind, "hash": _digest(m.group(0))}
                        )
                folded = text.casefold()
                hits = set(_WORD.findall(folded)) & single
                if prefilter is not None and prefilter.search(folded):
                    hits |= {t for t in multi if t in folded}
                for h in sorted(hits):
                    findings.append(
                        {"file": name, "record": i, "kind": "raw_token", "hash": _digest(h)}
                    )
    return {
        "strings_scanned": scanned,
        "tokens_searched": len(single) + len(multi),
        "weak_tokens_skipped": weak,
        "findings": findings[:MAX_FINDINGS],
        "passes": not findings,
    }


# -- distance to closest record ------------------------------------------------------------------
def _standardize(
    real: NDArray[np.float64], other: NDArray[np.float64]
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    mean = np.nanmean(real, axis=0)
    sd = np.nanstd(real, axis=0)
    sd = np.where(sd > 0, sd, 1.0)
    a = np.nan_to_num((real - mean) / sd)
    b = np.nan_to_num((other - mean) / sd)
    return a, b


def _nearest(query: NDArray[np.float64], pool: NDArray[np.float64]) -> NDArray[np.float64]:
    out = np.empty(len(query))
    sq_pool = (pool**2).sum(axis=1)
    chunk = max(1, min(256, 20_000_000 // max(len(pool), 1)))  # bounded memory
    for start in range(0, len(query), chunk):
        q = query[start : start + chunk]
        d2 = (q**2).sum(axis=1)[:, None] + sq_pool[None, :] - 2.0 * q @ pool.T
        nearest = pool[d2.argmin(axis=1)]  # exact distance to the candidate (no cancellation)
        out[start : start + chunk] = np.sqrt(((q - nearest) ** 2).sum(axis=1))
    return out


def dcr(
    panel: Panel,
    synthetic: Sequence[Mapping[str, float]],
    columns: Sequence[str],
    seed: int = 0,
    max_real: int = 200_000,
) -> dict[str, Any]:
    """Distance from each synthetic row to the closest real row (standardized columns),
    against the same distance between real rows. Every real row is compared up to
    `max_real` rows (a random subset beyond)."""
    cols = [c for c in columns if c in panel.values]
    if not synthetic or not cols:
        return {"skipped": "no synthetic rows"}
    real = np.stack([panel.values[c].ravel() for c in cols], axis=1)
    real = real[~np.isnan(real).all(axis=1)]
    syn = np.array([[r.get(c, np.nan) for c in cols] for r in synthetic], dtype=np.float64)
    rng = np.random.default_rng(seed)
    if len(real) > max_real:
        real = real[rng.choice(len(real), max_real, replace=False)]
    if len(real) < 4:
        return {"skipped": "fewer than 4 real rows"}
    a, b = _standardize(real, syn)
    d_syn = _nearest(b, a)
    hold = rng.choice(len(a), min(300, len(a) // 2), replace=False)
    rest = np.setdiff1d(np.arange(len(a)), hold)
    d_real = _nearest(a[hold], a[rest])
    tiny = 1e-9
    return {
        "columns": len(cols),
        "synthetic_rows": int(len(syn)),
        "real_rows": int(len(a)),
        "median_dcr": float(np.median(d_syn)),
        "median_real_to_real": float(np.median(d_real)),
        "copy_share": float(np.mean(d_syn < tiny)),
        "real_duplicate_share": float(np.mean(d_real < tiny)),
    }


def audit_exports(
    records: Mapping[str, Sequence[Any]],
    enclave: Enclave,
    spec: TwinSpec,
    panel: Panel,
    synthetic_rows: Sequence[Mapping[str, float]],
    row_level: bool,
    seed: int = 0,
) -> dict[str, Any]:
    """The full audit; raises `PrivacyError` if it fails (nothing is written then)."""
    report: dict[str, Any] = {"identifiers": scan(records, enclave.tokens)}
    if row_level:
        report["dcr"] = {"skipped": "row-level export allowed by the spec"}
    else:
        columns = [v.name for v in spec.variables if v.role not in ("latent", "id", "ignore")]
        d = dcr(panel, synthetic_rows, columns, seed)
        if "copy_share" in d:
            limit = spec.privacy.max_copy_share
            d["passes"] = not (
                d["copy_share"] > limit and d["copy_share"] > 2 * d["real_duplicate_share"]
            )
        report["dcr"] = d
    report["passes"] = report["identifiers"]["passes"] and report["dcr"].get("passes", True)
    if not report["passes"]:
        raise PrivacyError(
            "export audit failed (nothing written): "
            + ", ".join(
                sorted({f"{f['kind']} in {f['file']}" for f in report["identifiers"]["findings"]})
                + (
                    ["synthetic rows copy real rows"]
                    if not report["dcr"].get("passes", True)
                    else []
                )
            ),
            report,
        )
    return report


# -- prerequisites --------------------------------------------------------------------------------
def prerequisites(
    spec: TwinSpec,
    privacy: Mapping[str, Any] | PrivacyReport,
    row_level: bool,
    anchor: float,
    audit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Checklist (pass / warn / fail) a data owner reviews before an export."""
    p = privacy.to_dict() if isinstance(privacy, PrivacyReport) else dict(privacy)
    policy = spec.privacy
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    if p.get("demo_key"):
        if policy.synthetic_data:
            add("key", "pass", "public demonstration key on data declared synthetic")
        else:
            add("key", "fail", "public demonstration key on data not declared synthetic")
    else:
        add("key", "pass", "secret key from the environment (never written)")
    if policy.detect_pii:
        found = len(p.get("pii_findings", []))
        add("pii_scan", "pass", f"direct identifiers detected and removed: {found}")
    else:
        add("pii_scan", "warn", "PII detection disabled by the spec")
    pseudo = p.get("pseudonymized_columns", [])
    add(
        "pseudonymization",
        "pass" if pseudo or not spec.entity else "fail",
        f"HMAC-SHA256 tokens for {len(pseudo)} column(s)",
    )
    mini = p.get("data_minimization", {})
    add(
        "minimization",
        "pass",
        f"prepared table keeps {mini.get('kept_columns', '?')} column(s), "
        f"removes {mini.get('removed_columns', '?')}",
    )
    replaced = {
        "masked variables": len(p.get("masked_variables", [])),
        "aliased names": p.get("aliased_names", 0),
        "aliased categories": len(p.get("aliased_categories", [])),
    }
    any_replaced = any(replaced.values()) or bool(p.get("shifted_periods"))
    add(
        "sensitive_data_replacement",
        "pass" if any_replaced else "warn",
        ", ".join(f"{k}: {v}" for k, v in replaced.items())
        + f", period shift: {p.get('shifted_periods') or 'none'}"
        + ("" if any_replaced else " (internal names and scales exported as they are)"),
    )
    if row_level:
        add(
            "row_level",
            "pass" if policy.allow_row_level_export else "fail",
            "row-level export " + ("allowed" if policy.allow_row_level_export else "not allowed"),
        )
    else:
        add("row_level", "pass", "synthetic contexts only")
    limit = 1.0 if policy.allow_row_level_export else policy.max_anchor
    add(
        "history_anchor",
        "pass" if anchor <= limit else "fail",
        f"anchor {anchor:g} (limit {limit:g} without row-level permission)",
    )
    add(
        "graph_review",
        "warn" if spec.default_graph else "pass",
        "default graph, not reviewed" if spec.default_graph else "graph declared by the owner",
    )
    if audit is not None:
        ident = audit.get("identifiers", {})
        d = audit.get("dcr", {})
        add(
            "export_audit",
            "pass" if audit.get("passes") else "fail",
            f"{len(ident.get('findings', []))} finding(s); DCR copy share "
            f"{d.get('copy_share', 'n/a')}",
        )
    return {"passes": all(c["status"] != "fail" for c in checks), "checks": checks}


def require(checklist: Mapping[str, Any]) -> None:
    if not checklist["passes"]:
        failed = [c for c in checklist["checks"] if c["status"] == "fail"]
        raise PrivacyError(
            "prerequisites not met: " + "; ".join(f"{c['check']}: {c['detail']}" for c in failed)
        )
