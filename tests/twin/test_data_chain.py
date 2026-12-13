"""Contract, pseudonymization, calibration and augmentation."""

from __future__ import annotations

import csv
from pathlib import Path

import numpy as np
import pytest

from hospitalos.twin.augment import (
    Perturbation,
    bootstrap_episode,
    parametric_episode,
    replay_episode,
    sample_perturbation,
)
from hospitalos.twin.calibrate import RecordSet, TwinCalibration, calibrate, usual_hosting_delay
from hospitalos.twin.contract import (
    ContractError,
    StayExport,
    load_export,
    require_pseudonymized,
)
from hospitalos.twin.pseudonymize import PseudonymizationPolicy, Pseudonymizer, load_key

from .conftest import KEY


def _rewrite(
    source: Path, target: Path, edit: dict[str, str] | None = None, extra: str = ""
) -> None:
    with source.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    header = list(rows[0]) + ([extra] if extra else [])
    with target.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        for i, row in enumerate(rows):
            if extra:
                row[extra] = "x"
            if edit and i == 0:
                row.update(edit)
            writer.writerow(row)


def test_contract_counts_rejections_without_echoing_values(raw_export: StayExport) -> None:
    assert raw_export.rejected.get("chronologie_incoherente", 0) > 0
    assert all(" " not in reason for reason in raw_export.rejected)


def test_contract_refuses_identity_and_unknown_columns(raw_dir: Path, tmp_path: Path) -> None:
    for extra in ("nom_patient", "age"):
        target = tmp_path / f"{extra}.csv"
        _rewrite(raw_dir / "sejours.csv", target, extra=extra)
        with pytest.raises(ContractError):
            load_export(target, raw_dir / "capacite.csv")


def test_contract_requires_timezones(raw_dir: Path, tmp_path: Path) -> None:
    target = tmp_path / "naive.csv"
    _rewrite(raw_dir / "sejours.csv", target, edit={"heure_arrivee": "2025-09-01T10:00:00"})
    export = load_export(target, raw_dir / "capacite.csv")
    assert export.rejected["horodatage_invalide"] == 1


def test_pseudonymization_is_keyed_deterministic_and_preserves_week_pattern(
    raw_export: StayExport,
) -> None:
    policy = PseudonymizationPolicy()
    first, report = Pseudonymizer(KEY, "chu-label-x", policy).apply(raw_export)
    again, _ = Pseudonymizer(KEY, "chu-label-x", policy).apply(raw_export)
    other, _ = Pseudonymizer(b"z" * 40, "chu-label-x", policy).apply(raw_export)
    assert [s.stay_id for s in first.stays] == [s.stay_id for s in again.stays]
    assert not {s.stay_id for s in first.stays} & {s.stay_id for s in other.stays}
    require_pseudonymized(first)
    with pytest.raises(ContractError):
        require_pseudonymized(raw_export)
    originals = {s.stay_id: s for s in raw_export.stays}
    tokens = Pseudonymizer(KEY, "chu-label-x", policy)
    for stay in first.stays[:50]:
        source = next(
            v for k, v in originals.items() if tokens.token("S", "stay", k) == stay.stay_id
        )
        shift = stay.arrival - source.arrival.replace(minute=0, second=0, microsecond=0)
        assert shift.total_seconds() % (7 * 86400) == 0
        assert stay.arrival.minute == 0
        assert abs(shift.days) <= 7 * policy.max_shift_weeks
    assert report["legal_status"].startswith("pseudonymized")
    assert "chu-label-x" not in str(report) and KEY.decode() not in str(report)


def test_pseudonymization_merges_rare_destinations_and_drops_rare_units(
    raw_export: StayExport,
) -> None:
    result, report = Pseudonymizer(KEY, "s", PseudonymizationPolicy(k_min=200)).apply(raw_export)
    counts: dict[str, int] = {}
    for stay in result.stays:
        counts[stay.destination] = counts.get(stay.destination, 0) + 1
    assert report["destinations_merged_below_k"] > 0
    assert all(n >= 200 or name == "autre" for name, n in counts.items())
    assert report["rows_out"] == len(result.stays)


def test_key_must_be_long_enough(tmp_path: Path) -> None:
    short = tmp_path / "key"
    short.write_bytes(b"short")
    with pytest.raises(ValueError):
        load_key(short)


def test_calibration_preserves_volume_and_round_trips(records: RecordSet, tmp_path: Path) -> None:
    calibration = calibrate(records)
    weekly = len(records.records) / records.weeks
    assert calibration.arrival_rate.sum() == pytest.approx(weekly, rel=0.05)
    path = tmp_path / "calibration.json"
    calibration.save(path)
    loaded = TwinCalibration.load(path)
    assert np.allclose(loaded.arrival_rate, calibration.arrival_rate, atol=1e-5)
    assert usual_hosting_delay(records) is not None


def test_episodes_are_seeded_and_anchored(records: RecordSet) -> None:
    replay = replay_episode(records, 3, 1)
    window = records.window(168 * 3, 168 * 4)
    assert sum(len(h) for h in replay.arrivals) == len(window.records)
    assert replay.initial and replay.decision_end == replay.hours == 168
    with pytest.raises(ValueError):
        replay_episode(records, records.burn_in_weeks - 1, 1)  # no complete census yet
    a = bootstrap_episode(records, np.random.default_rng(5), weeks=1)
    b = bootstrap_episode(records, np.random.default_rng(5), weeks=1)
    assert a.spec == b.spec and a.arrivals == b.arrivals
    calibration = calibrate(records)
    generated = parametric_episode(calibration, np.random.default_rng(1), weeks=1)
    assert generated.hours == 336 and sum(len(h) for h in generated.arrivals) > 0
    surge = bootstrap_episode(
        records,
        np.random.default_rng(5),
        weeks=1,
        perturbation=Perturbation(family="epidemie", surge=(0, 168, 2.0)),
    )
    assert sum(len(h) for h in surge.arrivals[168:]) > 1.5 * sum(len(h) for h in a.arrivals[168:])
    closed = bootstrap_episode(
        records,
        np.random.default_rng(5),
        weeks=1,
        perturbation=Perturbation(family="fermeture_lits", closures=((0, 10, 20, 3),)),
    )
    assert closed.capacity[0, 168 + 10] == records.capacity[0] - 3
    assert closed.capacity[0, 168 + 20] == records.capacity[0]
    families = {sample_perturbation(np.random.default_rng(s), 5, 168).family for s in range(40)}
    assert families == {"nominal", "epidemie", "crise_aval", "fermeture_lits"}
