"""Shared fixtures: one small stand-in export, pseudonymized under a throwaway key."""

from __future__ import annotations

from pathlib import Path

import pytest

from hospitalos.twin.calibrate import RecordSet, to_records
from hospitalos.twin.contract import StayExport, load_export, write_export
from hospitalos.twin.demo_export import generate
from hospitalos.twin.pseudonymize import PseudonymizationPolicy, Pseudonymizer

KEY = b"k" * 32 + b"-test-only-never-a-real-key"


@pytest.fixture(scope="session")
def raw_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("raw")
    generate(directory, weeks=9, seed=3)
    return directory


@pytest.fixture(scope="session")
def raw_export(raw_dir: Path) -> StayExport:
    return load_export(raw_dir / "sejours.csv", raw_dir / "capacite.csv")


@pytest.fixture(scope="session")
def pseudo_dir(raw_export: StayExport, tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("pseudo")
    result, _ = Pseudonymizer(KEY, "site-test", PseudonymizationPolicy()).apply(raw_export)
    write_export(result, directory)
    return directory


@pytest.fixture(scope="session")
def records(pseudo_dir: Path) -> RecordSet:
    return to_records(load_export(pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv"))
