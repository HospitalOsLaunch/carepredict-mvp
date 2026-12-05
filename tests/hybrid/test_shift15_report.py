from __future__ import annotations

import hashlib
import json
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts.shift15_metrics import HORIZONS, POLICIES, REGIMES, summary
from scripts.shift15_report import render


def _panel(folder: Path) -> list[dict[str, Any]]:
    rows = []
    for horizon, regime, policy in product(HORIZONS, REGIMES, POLICIES):
        steps = [
            {
                "tick": t,
                "choice": "Maintien",
                "index": 0,
                "candidate": "</script><b>renfort</b>" if not t else None,
                "reason": "rejected" if not t else "no_candidate",
                "gain": 1 if not t else None,
                "success": 0.5 if not t else None,
                "loss": 0.0 if not t else None,
                "alerts": ["U2"] if not t else [],
                "cumulative_alerts": ["U2"],
            }
            for t in range(int(horizon[1:]) * 2)
        ]
        rows.append(
            {
                "site": 1,
                "draw": 0,
                "horizon": horizon,
                "regime": regime,
                "policy": policy,
                "initial": 0,
                "final": 0,
                "initial_label": "Maintien",
                "final_label": "Maintien",
                "changed_at": None,
                "delta": [0, 0, 0],
                "trace": steps,
            }
        )
    (folder / "rows.json").write_text(json.dumps(rows))
    (folder / "summary.json").write_text(json.dumps(summary(rows)))
    return rows


def test_report_reuses_trace_preserves_alerts_and_escapes_markup(tmp_path: Path) -> None:
    rows = _panel(tmp_path)
    files = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in ("rows.json", "summary.json")
    }
    manifest = {"scope": "smoke", "G2": "NO_GO", "files": files}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    html = render(tmp_path)
    assert html == render(tmp_path)
    assert "</script><b>renfort" not in html
    data = json.loads(html.split('id="payload">')[1].split("</script>")[0])
    assert data["sha256"] == files["rows.json"]
    assert len(data["rows"]) == len(rows)
    assert len(data["steps"]) == 16
    assert data["steps"][0]["candidate"] == rows[0]["trace"][0]["candidate"]
    assert all(step["cumulative_alerts"] == ["U2"] for step in data["steps"])
    (tmp_path / "rows.json").write_text(json.dumps(rows) + "\n")
    with pytest.raises(ValueError, match="manifest"):
        render(tmp_path)


def test_report_refuses_mismatched_summary(tmp_path: Path) -> None:
    _panel(tmp_path)
    path = tmp_path / "summary.json"
    data = json.loads(path.read_text())
    data["horizons"]["H4"]["verdicts"]["robust"]["passed"] = True
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Summary"):
        render(tmp_path)


@pytest.mark.parametrize("field,value", [("tick", 0), ("cumulative_alerts", []), ("choice", "X")])
def test_report_refuses_inconsistent_trace(tmp_path: Path, field: str, value: Any) -> None:
    rows = _panel(tmp_path)
    rows[0]["trace"][1][field] = value
    (tmp_path / "rows.json").write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="Decision times|Inconsistent"):
        render(tmp_path)


def test_report_refuses_unlinked_sensitivity(tmp_path: Path) -> None:
    _panel(tmp_path)
    path = tmp_path / "sensitivity.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="Sensitivity"):
        render(tmp_path, path)
