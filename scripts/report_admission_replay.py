"""Render a standalone French viewer from the two synthetic comparison reports."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def render(report: Path, precision: Path) -> str:
    a, b = (json.loads(p.read_bytes()) for p in (report, precision))
    if (
        a["manifest_sha256"] != b["manifest_sha256"]
        or a["primary"] != b["primary"]
        or b["samples"] != 256
        or b["horizon"] != "H8"
        or any(d["scope"] != "synthetic_development" for d in (a, b))
    ):
        raise ValueError("Require matched development reports")
    data = []
    for world in ("coupled", "control"):
        for d, horizon, draws in ((a, "H8", 64), (a, "H4", 64), (b, "H8", 256)):
            sites = {
                str(int(i)): rows[horizon] if draws == 64 else rows
                for i, rows in d["sites"][world].items()
            }
            params = d["summary"][world]
            summary = params[horizon] if draws == 64 else params
            data.append(
                {
                    "world": world,
                    "horizon": horizon,
                    "draws": draws,
                    "sites": sites,
                    "means": summary["means"],
                    "diff": summary["primary_minus_reference"],
                }
            )
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    template = Path(__file__).with_name("admission_replay.html.in").read_text()
    return template.replace("/*DATA*/[]", payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("report", "precision", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as f:
        f.write(render(args.report, args.precision))
