"""Independent finite-population check of the event qualification's estimands."""

from datetime import UTC, datetime, timedelta

import pytest

from scripts import evaluate_operational_dynamics as qualification


def enumerated_samples(site, train):
    """Eight earlier days per hour, followed by a strictly disjoint four-day holdout."""
    start = datetime(2026, 1 if train else 2, 1, tzinfo=UTC)
    rows = []
    for day in range(8 if train else 4):
        for hour in (8, 14):
            if train:
                # Scalar positives: 2/8 or 6/8. Four durations survive minute 45
                # in each hour and 1/4 or 3/4 of those finish before minute 75.
                positive = day < (2 if hour == 8 else 6)
                finish_within_30 = day - 4 < (1 if hour == 8 else 3)
                duration = 35 if day < 4 else (60 if finish_within_30 else 120)
            else:
                positive = day < (2 if hour == 8 else 4)
                duration = 60 if positive else 120
            outcomes = {
                "arrivals": 7 * int(positive),
                "workload": 180 * int(positive),
                "downstream": int(positive),
                "reinforcement": int(positive),
                "transport": duration,
                "cleaning": duration,
            }
            # The training long tail is censored at 90, after the scored threshold.
            rows.append((start + timedelta(days=day, hours=hour), outcomes, (train, train)))
    return rows


def test_probabilities_brier_and_reliability_against_enumerated_holdout(monkeypatch):
    monkeypatch.setattr(qualification, "TRAIN", (101,))
    monkeypatch.setattr(qualification, "TEST", (202,))
    monkeypatch.setattr(qualification, "local_samples", enumerated_samples)

    scores = qualification.check_forecasts()
    assert set(scores) == {
        "arrivals",
        "workload",
        "downstream",
        "reinforcement",
        "transport",
        "cleaning",
    }
    for target, score in scores.items():
        assert score["eligible"] == score["scored"] == 8
        assert score["cold_available"] == 0
        assert score["sites_with_scores"] == 1
        # p=(1/4,3/4), event rates=(1/2,1) with four observations in each group.
        assert score["brier_model"] == pytest.approx(3 / 16)
        assert score["brier_pooled_train"] == pytest.approx(1 / 4)
        assert score["mean_probability_minus_outcome_ci"] == pytest.approx([-1 / 4] * 3)
        assert score["brier_model_minus_pooled_ci"] == pytest.approx([-1 / 16] * 3)
        bins = score["reliability_bins"]
        assert [(b["count"], b["mean_forecast"], b["event_rate"]) for b in bins] == [
            (0, None, None),
            (4, 0.25, 0.5),
            (0, None, None),
            (4, 0.75, 1.0),
        ]
        if target in ("transport", "cleaning"):
            # P(T<=30)=0 from onset, while the correct clock is conditional on T>45.
            assert score["brier_pooled_reset_clock"] == pytest.approx(3 / 4)
        else:
            # For two atoms, CRPS = atom separation times the Brier score.
            span = {"arrivals": 7, "workload": 180, "downstream": 1, "reinforcement": 1}[target]
            assert score["crps_model"] == pytest.approx([span * 3 / 16] * 3)
            assert score["crps_model_minus_pooled"] == pytest.approx([-span / 16] * 3)
            # The hourly lower medians are 0 and span; the pooled lower median is 0.
            assert score["median_mae_model"] == pytest.approx([span / 4] * 3)
            assert score["median_mae_pooled_train"] == pytest.approx([span * 3 / 4] * 3)
