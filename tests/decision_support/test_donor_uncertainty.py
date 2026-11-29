from datetime import UTC, datetime

import numpy as np
from fastapi.testclient import TestClient

from hospitalos.decision_support.snapshot import load_profile
from scripts.evaluate_donor_uncertainty import (
    RISK_CAP,
    SITES,
    THRESHOLDS,
    ValidationRow,
    choices,
    cluster_interval,
    decide,
    design_origin,
    history_for,
    request,
    selected_threshold,
    shift_for,
    ward_contexts,
)
from services.api.hybrid_app import app


def test_heldout_sites_and_donor_dispersion_are_distinct_and_observable() -> None:
    assert not (set(SITES["test"]) & (set(SITES["validation"]) | set(SITES["development"])))
    a, quiet = design_origin("test", 80, 0)
    b, volatile = design_origin("test", 80, 2)
    at = datetime(2026, 12, 10, 8, tzinfo=UTC)
    profile = load_profile()
    assert b.residents[0] == a.residents[0] + 1
    np.testing.assert_equal(a.resident_care, b.resident_care)
    ctx_a = ward_contexts(request(a, at, [])["wards"], at, profile)
    ctx_b = ward_contexts(request(b, at, [])["wards"], at, profile)
    assert ctx_a["donor", "IDE"] != ctx_b["donor", "IDE"]
    for k in range(8):
        qa = shift_for(a, quiet, np.random.default_rng(k))
        qb = shift_for(b, volatile, np.random.default_rng(k))
        assert qb.present == qa.present
        mean = 23 + 80 % 3
        assert abs(qa.background[0, 0, 0] - mean) == 3
        assert qb.background[0, 0, 0] - mean == 6 * (qa.background[0, 0, 0] - mean)
        np.testing.assert_equal(qa.background[1:], qb.background[1:])


def test_endpoint_history_matched_and_mask_triggers_expected_fallback() -> None:
    at = datetime(2024, 12, 10, 8, tzinfo=UTC)
    o, _ = design_origin("development", 20, 0)
    profile = load_profile()
    rows = history_for("development", 20, profile)
    assert max(r["available_at"] for r in rows) < at.isoformat()
    with TestClient(app) as client:
        d = decide(client, request(o, at, rows), at, profile)
        assert d.blocks == 8 and not d.reasons and set(d.probability) == {1, 2}
        donor_ctx = ward_contexts(request(o, at, [])["wards"], at, profile)["donor", "IDE"]
        donor_hour = [
            r["value"]
            for r in rows
            if r["target"] == "background_workload"
            and r["context"] == donor_ctx
            and r["unit_id"] == "donor"
            and r["start"] == r["background_origin"]
        ]
        assert d.margin == 60 * o.roster[0, 0] - o.resident_care[0, 0] - np.mean(donor_hour)
        assert d.gated == (d.network if d.probability.get(d.network, 0.0) <= RISK_CAP else 0)
        body = request(o, at, [r for r in rows if r["target"] != "reinforcement"])
        missing = decide(client, body, at, profile)
        assert set(missing.reasons) == {
            "insufficient_aligned_history",
            "mobile_attendance_history_required:mobile",
        }
        assert not missing.probability
        assert set(choices(missing, -60).values()) == {0}


def test_validation_ties_favour_stricter_rule_and_site_ratio_uses_loan_counts() -> None:
    rows: list[ValidationRow] = [
        {"gains": [0, 4], "assignments": [{"margin": 1}] * len(THRESHOLDS)}
    ]
    threshold, _ = selected_threshold(rows)
    assert threshold == float("inf")
    interval = cluster_interval([1, 0], [1, 3], np.array([[0, 0], [1, 1], [0, 1]]))
    assert interval["estimate"] == 0.25
    assert cluster_interval([0], [0], np.array([[0]]))["estimate"] is None
