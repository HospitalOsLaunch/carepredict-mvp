"""Build a standalone French explorer of synthetic paired replanning decisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from scripts.shift15_metrics import summary

TOKEN = "__SHIFT15_PAYLOAD__"
TEMPLATE = Path(__file__).with_name("shift15_view.html.in")
Record = dict[str, Any]


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _trace(row: Record) -> list[Record]:
    steps = row["trace"]
    end = {"H4": 8, "H8": 16}[row["horizon"]]
    if len(steps) != end:
        raise ValueError("Expected one decision per half-hour")
    result = []
    alerts: set[str] = set()
    for tick, step in enumerate(steps):
        if type(step["tick"]) is not int or step["tick"] != tick:
            raise ValueError("Decision times must cover the horizon")
        prefix = (
            "final" if row["changed_at"] is not None and tick >= row["changed_at"] else "initial"
        )
        alerts.update(step["alerts"])
        if (
            step["index"] != row[prefix]
            or step["choice"] != row[prefix + "_label"]
            or sorted(alerts) != step["cumulative_alerts"]
        ):
            raise ValueError("Inconsistent decision history or cumulative alerts")
        for key in ("success", "loss"):
            value = step[key]
            if value is not None and not 0 <= value <= 1:
                raise ValueError("Invalid simulated frequency")
        fields = {
            k: step[k]
            for k in (
                "tick",
                "choice",
                "candidate",
                "alerts",
                "reason",
                "gain",
                "success",
                "loss",
            )
        }
        fields["regimes"] = step.get("regimes", {})
        fields["cumulative_alerts"] = step["cumulative_alerts"]
        result.append(fields)
    return result


def _compact(rows: list[Record]) -> tuple[list[Record], list[Record]]:
    # Repeated decisions share a single inert record in the downloadable report.
    records: list[Record] = []
    indices: dict[str, int] = {}
    steps: list[Record] = []
    for row in rows:
        record = {
            k: row[k]
            for k in (
                "site",
                "draw",
                "regime",
                "horizon",
                "policy",
                "initial_label",
                "final_label",
                "changed_at",
                "delta",
            )
        }
        refs: list[int] = []
        for step in _trace(row):
            key = _encode(step)
            if key not in indices:
                indices[key] = len(steps)
                steps.append(step)
            refs.append(indices[key])
        records.append({**record, "trace": refs})
    return records, steps


def _matches(left: Any, right: Any) -> bool:
    if isinstance(left, dict) and isinstance(right, dict):
        return all(k in right and _matches(v, right[k]) for k, v in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _matches(a, b) for a, b in zip(left, right, strict=True)
        )
    if type(left) is float and type(right) in (float, int):
        return math.isclose(left, right, rel_tol=1e-10, abs_tol=1e-10)
    return type(left) is type(right) and left == right


def render(folder: Path, sensitivity: Path | None = None) -> str:
    paths = ("rows.json", "summary.json")
    hashes = {}
    for name in paths:
        with (folder / name).open("rb") as stream:
            hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    scope = "unverified"
    if (folder / "manifest.json").exists():
        manifest = json.loads((folder / "manifest.json").read_bytes())
        scope = manifest["scope"]
        if (
            scope not in ("smoke", "synthetic_development")
            or manifest["G2"] != "NO_GO"
            or any(manifest["files"][name] != hashes[name] for name in paths)
        ):
            raise ValueError("Expected matching offline research manifest")
    with (folder / "rows.json").open(encoding="utf-8") as stream:
        rows = json.load(stream)
    supplied = json.loads((folder / "summary.json").read_bytes())
    verified = summary(rows)
    if not _matches(verified, supplied):
        raise ValueError("Summary does not reproduce the paired rows")
    extra = None
    if sensitivity is not None:
        extra = json.loads(sensitivity.read_bytes())
        if (
            scope == "unverified"
            or extra["scope"] != scope
            or extra["G2"] != "NO_GO"
            or extra["manifest_sha256"]
            != hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()
            or extra["audit"]["rows"] != len(rows)
            or extra["audit"]["sites"] != verified["sites"]
            or extra["audit"]["draws_per_site"] != verified["draws_per_site"]
            or extra["audit"]["summary_match"] is not True
            or set(extra["halves"]) != {"blind_first", "blind_last"}
        ):
            raise ValueError("Sensitivity analysis must match the original manifest and panel")
    compact, steps = _compact(rows)
    payload = _encode(
        {
            "summary": verified,
            "sensitivity": extra,
            "rows": compact,
            "steps": steps,
            "sha256": hashes["rows.json"],
            "scope": scope,
        }
    ).replace("<", r"\u003c")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count(TOKEN) != 1:
        raise ValueError("Expected one report placeholder")
    return template.replace(TOKEN, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--sensitivity", type=Path)
    args = parser.parse_args()
    html = render(args.input, args.sensitivity)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(html)


if __name__ == "__main__":
    main()
