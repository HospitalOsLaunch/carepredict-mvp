"""Build the offline MAIN-H4-13 explorer from the paired, sealed development results."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from scripts.adaptive_replay import REFERENCE, read
from scripts.selection_risk import MAX_LOSS, MIN_SUCCESS

TEMPLATE = Path(__file__).with_name("selection_view.html.in")
TOKEN = "__SELECTION_DATA__"


def render(scores: Path, summary: Path, sensitivity: Path | None = None) -> str:
    data, report = read(scores), read(summary)
    digest = hashlib.sha256(scores.read_bytes()).hexdigest()
    if report["scores_sha256"] != digest:
        raise ValueError("Summary and scores belong to different runs")
    if data["scope"] != "synthetic_development" or data["G2"] != "NO_GO":
        raise ValueError("Expected development-only results")
    rows = data["rows"]
    for row in rows:
        for block in row["horizons"].values():
            for arm in block["arms"].values():
                f, c = arm["forecast"], arm["calibrated"]
                if (
                    c["selected_plan"] != "no_op"
                    or c["choice"] != f["choice"]
                    or c["flagged"] != f["flagged"]
                ):
                    raise ValueError("Inconsistent comparison or review flags")
                arm.pop("metrics")
    payload: dict[str, Any] = {
        "rows": rows,
        "results": report["results"],
        "checks": report["checks"],
        "reference": REFERENCE,
        "success": MIN_SUCCESS,
        "loss": MAX_LOSS,
        "digest": digest,
    }
    if sensitivity is not None:
        extra = read(sensitivity)
        if (
            extra["scope"] != "post_hoc_synthetic_development"
            or extra["issued_sha256"] != data["issued_sha256"]
        ):
            raise ValueError("Sensitivity and scores belong to different decisions")
        payload["sensitivity"] = extra
    # Keep all supplied strings inert inside the script element, including closing tags.
    encoded = json.dumps(payload, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count(TOKEN) != 1:
        raise ValueError("Expected a single template placeholder")
    return template.replace(TOKEN, encoded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scores", "summary", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sensitivity", type=Path)
    args = parser.parse_args()
    html = render(args.scores, args.summary, args.sensitivity)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main()
