"""Standalone French report of synthetic policy decisions and paired control outcomes."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any

Row = dict[str, Any]
TOKEN = "__SHIFT16_PAYLOAD__"
TEMPLATE = Path(__file__).with_name("shift16_view.html.in")
STEP = (
    "tick",
    "choice",
    "candidate",
    "reason",
    "prior",
    "locked",
    "gain",
    "success",
    "loss",
    "corrected_success",
    "corrected_loss",
    "alerts",
    "cumulative_alerts",
    "observed",
    "won",
    "harmed",
    "delta",
)
OUTLOOK = ("success", "loss", "corrected_success", "corrected_loss", "won", "harmed", "delta")


def _encode(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _equivalent(a: Any, b: Any) -> bool:
    if type(a) is float and type(b) in (float, int):
        return math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-12)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equivalent(v, b[k]) for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equivalent(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


def _compact(rows: list[Row]) -> tuple[list[Row], list[Row]]:
    # Keep one copy of each repeated decision, including its retrospective targets.
    records = []
    steps: list[Row] = []
    ids: dict[str, int] = {}
    for r in rows:
        record = {
            k: r[k]
            for k in ("site", "draw", "regime", "end", "policy", "delta", "actions", "final")
        }
        trace = r["trace"]
        if r["end"] not in (8, 16) or len(trace) != r["end"]:
            raise ValueError("Incomplete review history")
        flags: set[str] = set()
        prior = 0
        refs = []
        choice = "Maintien"
        for t, s in enumerate(trace):
            flags.update(s["alerts"])
            if (
                s["tick"] != t
                or s["prior"] != prior
                or s["cumulative_alerts"] != sorted(flags)
                or s["reason"] not in ("selected", "rejected", "unsupported", "no_candidate")
            ):
                raise ValueError("Inconsistent decision chronology or alerts")
            if s["reason"] == "selected":
                if s["candidate"] is None:
                    raise ValueError("No candidate selected")
                choice = s["candidate"]
                prior += 1
            if s["choice"] != choice:
                raise ValueError("Decision does not preserve the selected plan")
            step = {k: s[k] for k in STEP}
            if r["policy"] == "calibrated":
                data = s["outlook"]
                if s["locked"] and (
                    data["corrected_success"] != 0
                    or data["corrected_loss"] != 0
                    or data["won"]
                    or data["harmed"]
                    or any(data["delta"])
                ):
                    raise ValueError("A locked continuation cannot have any additional effect")
                step["outlook"] = {k: data[k] for k in OUTLOOK}
            for k in ("regimes", "n_options"):
                if k in s:
                    step[k] = s[k]
            key = _encode(step)
            if key not in ids:
                ids[key] = len(steps)
                steps.append(step)
            refs.append(ids[key])
        if r["actions"] != prior or r["final"] != choice:
            raise ValueError("Inconsistent final plan")
        records.append({**record, "trace": refs})
    return records, steps


def controls(feasibility: Path, second: Path) -> Row:
    from scripts.shift16_feasibility import aggregate
    from scripts.shift16_second import describe

    f = json.loads(feasibility.read_bytes())
    d = json.loads((second / "summary.json").read_bytes())
    if (
        f["G2"] != "NO_GO"
        or d["G2"] != "NO_GO"
        or f["summary"] != aggregate({int(k): v for k, v in f["sites"].items()})
        or d["horizons"] != describe(json.loads((second / "rows.json").read_bytes()))
    ):
        raise ValueError("Inconsistent supplementary results")
    return {"menu": f["summary"], "second": d["horizons"]}


def render(folder: Path, extra: Row | None = None) -> str:
    from scripts.shift16_metrics import summary

    manifest = json.loads((folder / "manifest.json").read_bytes())
    if manifest["G2"] != "NO_GO" or manifest["scope"] not in ("smoke", "synthetic_development"):
        raise ValueError("Expected an offline synthetic panel")
    hashes = manifest["files"]
    for name in ("rows.json", "summary.json", "maps.json", "calibration_rows.json"):
        with (folder / name).open("rb") as f:
            actual = hashlib.file_digest(f, "sha256").hexdigest()
        if actual != hashes[name]:
            raise ValueError(f"Manifest mismatch for {name}")
    rows = json.loads((folder / "rows.json").read_bytes())
    supplied = json.loads((folder / "summary.json").read_bytes())
    if not _equivalent(summary(rows), supplied):
        raise ValueError("Summary does not reproduce the paired outcomes")
    compact, steps = _compact(rows)
    payload = _encode(
        {
            "scope": manifest["scope"],
            "sha256": hashes["rows.json"],
            "summary": supplied,
            "extra": extra,
            "rows": compact,
            "steps": steps,
        }
    ).replace("<", r"\u003c")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count(TOKEN) != 1:
        raise ValueError("Expected exactly one report placeholder")
    return template.replace(TOKEN, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--feasibility", type=Path)
    parser.add_argument("--second", type=Path)
    args = parser.parse_args()
    if bool(args.feasibility) != bool(args.second):
        parser.error("Supply both supplementary inputs together")
    html = render(args.input, controls(args.feasibility, args.second) if args.second else None)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main()
