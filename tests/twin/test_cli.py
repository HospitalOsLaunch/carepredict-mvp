"""End-to-end command line on a small stand-in."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hospitalos.twin.__main__ import main


def test_demo_chain_writes_report_without_identifiers(tmp_path: Path) -> None:
    work = tmp_path / "demo"
    main(
        [
            "demo",
            "--workdir", str(work),
            "--weeks", "8",
            "--iterations", "2",
            "--episodes", "1",
            "--test-weeks", "2",
            "--oracle-episodes", "0",
            "--variants", "grpo",
        ]
    )  # fmt: skip
    results = work / "resultats"
    report = json.loads((results / "report.json").read_text())
    assert report["status"] == "PROTOTYPE_UNVALIDATED"
    assert set(report["training"]) == {"hybride_rl_sdpo", "grpo"}
    assert report["interpretable"] == report["fidelity"]["pass"]
    assert report["held_out_real_weeks"]["baseline"] == "regle_hebergement"
    assert set(report["misspecification"]) and set(report["tuned_baselines"])
    text = (results / "report.md").read_text() + (results / "calibration.json").read_text()
    assert "SEJ" not in text and "UF21" not in text
    pseudo = (work / "pseudonymise" / "sejours.csv").read_text()
    assert "SEJ" not in pseudo and "UF21" not in pseudo
    with pytest.raises(SystemExit):
        main(["demo", "--workdir", str(work)])  # refuses to overwrite


def test_train_refuses_raw_identifiers(tmp_path: Path, raw_dir: Path) -> None:
    with pytest.raises(SystemExit):
        main(["train", "--input", str(raw_dir), "--output", str(tmp_path / "out")])
