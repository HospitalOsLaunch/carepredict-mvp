from __future__ import annotations

import hashlib
import json
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts.shift16_metrics import summary
from scripts.shift16_policy import POLICIES, REGIMES
from scripts.shift16_report import render

Row = dict[str, Any]


def _save(folder: Path, rows: list[Row]) -> None:
    files = {}
    for name, value in (
        ("rows.json", rows),
        ("summary.json", summary(rows)),
        ("maps.json", {}),
        ("calibration_rows.json", []),
    ):
        blob = json.dumps(value).encode()
        (folder / name).write_bytes(blob)
        files[name] = hashlib.sha256(blob).hexdigest()
    (folder / "manifest.json").write_text(
        json.dumps({"scope": "smoke", "G2": "NO_GO", "files": files})
    )


def _panel(folder: Path) -> list[Row]:
    rows = []
    for end, regime, policy in product((8, 16), REGIMES, POLICIES):
        trace = []
        for t in range(end):
            step: Row = {
                "tick": t,
                "choice": "Maintien",
                "candidate": "</script><b>test</b>" if not t else None,
                "reason": "rejected" if not t else "no_candidate",
                "prior": 0,
                "locked": bool(t),
                "gain": 10 if not t else None,
                "success": 0.4 if not t else None,
                "loss": 0.2 if not t else None,
                "corrected_success": 0.3 if not t and policy == "calibrated" else None,
                "corrected_loss": 0.2 if not t and policy == "calibrated" else None,
                "alerts": ["U0"] if not t else [],
                "cumulative_alerts": ["U0"],
                "observed": [[2, 5, 3.1, 1]] * 3,
                "won": False if not t else None,
                "harmed": False if not t else None,
                "delta": [0.0, 0.0, 0.0] if not t else None,
            }
            if policy == "calibrated":
                step["outlook"] = {
                    "success": 0.0,
                    "loss": 0.0,
                    "corrected_success": 0.0,
                    "corrected_loss": 0.0,
                    "won": False,
                    "harmed": False,
                    "delta": [0.0, 0.0, 0.0],
                }
            trace.append(step)
        rows.append(
            {
                "site": 1,
                "draw": 0,
                "regime": regime,
                "end": end,
                "policy": policy,
                "delta": [0.0, 0.0, 0.0],
                "actions": 0,
                "final": "Maintien",
                "won": False,
                "harmed": False,
                "trace": trace,
            }
        )
    _save(folder, rows)
    return rows


def test_reproducible_offline_report_preserves_both_targets(tmp_path: Path) -> None:
    rows = _panel(tmp_path)
    html = render(tmp_path)
    assert html == render(tmp_path)
    assert "</script><b>test" not in html
    data = json.loads(html.split('id="payload">')[1].split("</script>")[0])
    assert len(data["rows"]) == len(rows)
    assert len(data["steps"]) < sum(r["end"] for r in rows)
    for row, packed in zip(rows, data["rows"], strict=True):
        for s, idx in zip(row["trace"], packed["trace"], strict=True):
            assert data["steps"][idx] == s


def test_manifest_and_summary_must_match(tmp_path: Path) -> None:
    _panel(tmp_path)
    path = tmp_path / "summary.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="Manifest"):
        render(tmp_path)
    m = tmp_path / "manifest.json"
    record = json.loads(m.read_bytes())
    record["files"]["summary.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    m.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="Summary"):
        render(tmp_path)


@pytest.mark.parametrize(
    "field,value", [("choice", "X"), ("cumulative_alerts", []), ("locked_effect", 1.0)]
)
def test_report_rejects_impossible_histories(tmp_path: Path, field: str, value: Any) -> None:
    rows = _panel(tmp_path)
    step = rows[-1]["trace"][1]
    if field == "locked_effect":
        step["outlook"]["corrected_success"] = value
    else:
        step[field] = value
    _save(tmp_path, rows)
    with pytest.raises(ValueError, match="Decision|Inconsistent|locked"):
        render(tmp_path)
