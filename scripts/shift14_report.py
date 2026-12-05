"""Create the offline French explorer for paired changes of regime and combined plans."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from scripts.adaptive_replay import read

Row = dict[str, Any]
TEMPLATE = Path(__file__).with_name("shift14_view.html.in")
TOKEN = "__SHIFT14_PAYLOAD__"
CONDITIONS = ("stable", "shift", "delay", "both")
TICKS = (4, 9, 15)
HORIZONS = ("H4", "H8")
RISKS = ("p_success", "p_loss60", "p_gain", "p_worse")


def subset(obj: Row, keys: tuple[str, ...]) -> Row:
    return {k: obj[k] for k in keys}


def compact(row: Row) -> Row:
    if row["selected_plan"] != "no_op":
        raise ValueError("Only non-executing comparisons are supported")
    item = subset(row, ("site", "condition", "tick", "monitor", "actions"))
    item["labels"] = row.get("labels", {})
    item["horizons"] = {}
    actions = item["actions"]
    for h in HORIZONS:
        block = row["horizons"][h]
        f = subset(
            block["forecast"],
            ("plans", "unit_ids", "predicted_by_unit", "flagged", "flagged_by_unit", *RISKS),
        )
        pred = subset(block["calibrated"], RISKS)
        control = subset(block["control"], ("by_unit", *RISKS))
        names = f["plans"]
        if (
            block["review"]
            != ("no_op" if row["monitor"]["withhold"] else block["screen"]["combined"])
            or names[0] != "no_op"
            or actions["no_op"]
            or len(set(names)) != len(names)
            or set(names) != set(actions)
            or any(name not in names for name in block["screen"].values())
            or any(len(v) != len(names) for v in [*pred.values(), *control.values()])
            or len(f["flagged_by_unit"]) != len(names)
            or any(
                any(flags) != alert
                for flags, alert in zip(f["flagged_by_unit"], f["flagged"], strict=True)
            )
        ):
            raise ValueError("Invalid comparison menu or original review flags")
        item["horizons"][h] = {
            "forecast": f,
            "calibrated": pred,
            "control": control,
            "screen": block["screen"],
            "compensation": block["compensation"],
            "aliases": block["aliases"],
            "metrics": subset(block["metrics"], ("reliability", "best_single")),
        }
    return item


def direction_panels(folder: Path, rows: list[Row]) -> Row:
    settings = read(folder / "thresholds.json")
    limits = settings["thresholds"]
    if (
        settings["scope"] != "exploratory_detection_only"
        or settings["G2"] != "NO_GO"
        or set(limits) != {"original", "directional", "privileged"}
        or any(
            r["monitor"]["bundle"] != settings["bundle"]
            or r["monitor"]["threshold"] != limits["original"]
            for r in rows
        )
    ):
        raise ValueError("Different model or primary detection threshold")
    primary = {r["site"] for r in rows}
    panels: Row = {}
    for name in ("original", "independent"):
        panel = read(folder / (name + ".json"))
        pairs = panel["rows"]
        sites = {v["site"] for v in pairs}
        if (
            any(panel.get(k) != v for k, v in settings.items())
            or len(pairs) != panel["sites"]
            or len(sites) != len(pairs)
            or (name == "original" and sites != primary)
            or (name == "independent" and (len(sites) != 48 or not sites.isdisjoint(primary)))
            or any(
                tuple(x["tick"] for x in v[c]) != TICKS for v in pairs for c in ("stable", "shift")
            )
        ):
            raise ValueError("Incompatible directional detection panel")
        counts = {
            m: {
                c: sum(any(x[m] > limits[m] for x in v[c][1:]) for v in pairs)
                for c in ("stable", "shift")
            }
            for m in limits
        }
        same = {
            str(t): sum(
                v["stable"][i]["prefix_sha256"] == v["shift"][i]["prefix_sha256"] for v in pairs
            )
            for i, t in enumerate(TICKS)
        }
        if counts != panel["alerts"] or same != panel["indistinguishable"]:
            raise ValueError("Inconsistent directional detection counts")
        panels[name] = subset(panel, ("sites", "alerts", "indistinguishable"))
    return panels


def render(
    scores: Path, summary: Path, sensitivity: Path | None = None, direction: Path | None = None
) -> str:
    scored, report = read(scores), read(summary)
    digest = hashlib.sha256(scores.read_bytes()).hexdigest()
    if report["scores_sha256"] != digest:
        raise ValueError("Summary and scores must refer to the same run")
    if any(r["scope"] != "synthetic_development" or r["G2"] != "NO_GO" for r in (scored, report)):
        raise ValueError("Require development-only results")
    if scored["draws"] != [1, 32]:
        raise ValueError("Expected the 32 primary controls")
    rows = scored["rows"]
    sites = sorted({r["site"] for r in rows})
    expected = {(s, c, t) for s in sites for c in CONDITIONS for t in TICKS}
    actual = {(r["site"], r["condition"], r["tick"]) for r in rows}
    if len(sites) != 24 or actual != expected or len(actual) != len(rows):
        raise ValueError("Require matched sites, regimes and times")
    payload: Row = {
        "digest": digest,
        "sites": sites,
        "rows": [compact(r) for r in rows],
        "results": report["results"],
    }
    if direction is not None:
        payload["direction"] = direction_panels(direction, rows)
    if sensitivity is not None:
        extra = read(sensitivity)
        if (
            extra["scope"] != "post_hoc_synthetic_development"
            or extra["G2"] != "NO_GO"
            or extra["draws"] != [33, 96]
            or extra["issued_sha256"] != scored["issued_sha256"]
        ):
            raise ValueError("New controls must use the same sealed decisions")
        payload["fresh"] = extra["results"]
    # Keep all data inert within the script element, including possible closing tags.
    encoded = json.dumps(payload, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count(TOKEN) != 1:
        raise ValueError("Expected one report placeholder")
    return template.replace(TOKEN, encoded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("scores", "summary", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--sensitivity", type=Path)
    parser.add_argument("--direction", type=Path)
    args = parser.parse_args()
    html = render(args.scores, args.summary, args.sensitivity, args.direction)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as out:
        out.write(html)


if __name__ == "__main__":
    main()
