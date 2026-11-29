from datetime import timedelta
from fractions import Fraction

import pytest

from hospitalos.decision_support.candidates import make_plan
from hospitalos.decision_support.contracts import Distribution
from hospitalos.decision_support.reference_forecaster import (
    ForecastConfig,
    ReferenceForecaster,
    SampledProvider,
)
from hospitalos.operational.cleaning_bridge import apply_cleaning_forecasts
from hospitalos.operational.commitments import project_network_commitments
from hospitalos.operational.event_forecasts import EventForecastModel, EventRecord

from .test_shared_commitments import HID, H, T, U, inputs, report, state

M = timedelta(minutes=1)


def cleaning(**kwargs):
    base = {
        "kind": "cleaning",
        "resource_id": "dirty",
        "status": "in_progress",
        "effect_state": "active",
        "started_at": T - 45 * M,
        "effective_from": T - 45 * M,
        "effective_until": None,
        "skill": None,
    }
    return report(**(base | kwargs))


def projection(row=None, *, as_of=T, issues=()):
    hybrid, (snap,), profile = inputs(as_of)
    snap = snap.model_copy(update={"issues": issues})
    return project_network_commitments(state(row or cleaning(), at=as_of), hybrid, (snap,)), profile


def history(durations, *, age=45 * M, as_of=T):
    start = T - age
    rows = []
    for i, (duration, observed) in enumerate(durations):
        stamp = start - timedelta(days=30 + i)
        end = stamp + duration
        rows.append(
            EventRecord(
                sample_id=f"job{i}",
                unit_id=U,
                hospital_id=HID,
                target="cleaning",
                start=stamp,
                end=end,
                observed=observed,
                available_at=end,
            )
        )
    return EventForecastModel.fit(rows, as_of=as_of, min_samples=1)


def bed(p):
    return next(b for b in p.staffing[0].beds if b.bed_id == "dirty")


def codes(p):
    return {(limit.engine, limit.code) for limit in p.unsupported}


def test_h24_draws_one_residual_on_public_pmf_and_occupies_exact_same_job():
    row = cleaning()
    p, profile = projection(row, issues=("cleaning_duration_unknown:dirty", "unrelated"))
    model = history([(t * M, True) for t in (44, 50, 95, 106, 170)])
    actual, (binding,) = apply_cleaning_forecasts(p, model)
    dist = bed(actual).cleaning
    assert dist.support == (1, 2, 3) and dist.weights == (2, 1, 1)
    assert binding.source == "learned_residual" and binding.native_hours == dist
    assert (binding.effect_id, binding.started_at, binding.estimated_end, binding.support) == (
        row.effect_id,
        T - 45 * M,
        None,
        4,
    )
    assert binding.tail_probability == 0
    assert bed(actual).provenance.obs_id == row.effect_id and bed(actual).status == "cleaning"
    assert actual.ledger is p.ledger and actual.hybrid is p.hybrid
    assert bed(p).status == "dirty" and actual.staffing[0].issues == ("unrelated",)
    assert codes(actual) == codes(p) - {("staffing", "residual_cleaning_estimate_required")}
    assert ("hybrid", "in_progress_cleaning_unrepresentable") in codes(actual)
    assert p.staffing[0].fingerprint != actual.staffing[0].fingerprint
    assert actual.staffing[0].snapshot_id == "snap-" + actual.staffing[0].fingerprint[:12]
    repeat, metadata = apply_cleaning_forecasts(actual, model)
    assert repeat == actual and metadata == (binding,)

    snap = actual.staffing[0]
    seeds = tuple(range(24))
    plan = make_plan(snap, "auto", (), "H24")
    engine = ReferenceForecaster()
    config = ForecastConfig(profile, None, seeds, T, 24)
    durations = set()
    for seed, run in zip(seeds, engine.runs(snap, plan, config), strict=True):
        predicted = SampledProvider(seed).draw("cleaning_remaining", "dirty", dist)
        assert [job for job in run.cleaning_jobs if job[0] == "dirty"] == [
            ("dirty", "in_progress", 0, predicted)
        ]
        assert run.bed_clean_at["dirty"] == [predicted]
        durations.add(predicted)
    assert durations == {1, 2, 3}
    assert engine.forecast(snap, plan, config).admissible


def test_valid_public_eta_takes_priority_and_expired_eta_can_be_replaced():
    model = history([(120 * M, True)])
    p, _ = projection(cleaning(estimated_end=T + 31 * M))
    kept, (binding,) = apply_cleaning_forecasts(p, model)
    assert kept is p and binding.source == "announced_eta"
    assert binding.native_hours.support == (1,) and binding.fit_as_of is None
    p, _ = projection(cleaning(estimated_end=T))
    current, (binding,) = apply_cleaning_forecasts(p, model)
    assert binding.source == "learned_residual" and binding.estimated_end == T
    assert bed(current).cleaning.support == (2,)


@pytest.mark.parametrize(
    ("durations", "reason", "tail"),
    [
        ([(60 * M, True), (130 * M, False)], "right_censored_tail", 0.5),
        ([(45 * M, True)], "insufficient_at_risk", None),
        ([(45 * M + i * H, True) for i in range(1, 14)], "too_many_native_hours", 0.0),
    ],
)
def test_unidentified_or_unrepresentable_law_keeps_existing_snapshot_and_limits(
    durations, reason, tail
):
    p, _ = projection()
    kept, (binding,) = apply_cleaning_forecasts(p, history(durations))
    assert kept is p
    assert binding.source == "native_unchanged" and binding.reason == reason
    assert binding.tail_probability == tail and binding.native_hours is None
    assert ("staffing", "residual_cleaning_estimate_required") in codes(kept)


def test_microsecond_resolution_boundary_and_after_horizon_are_conservative():
    age = timedelta(minutes=4, microseconds=500_000)
    # At this age subtracting two float-minute durations produces 60+epsilon.
    p, _ = projection(cleaning(started_at=T - age, effective_from=T - age))
    durations = [(age + delta, True) for delta in (H, H + timedelta(microseconds=1), 30 * H)]
    mapped, (binding,) = apply_cleaning_forecasts(p, history(durations, age=age))
    assert bed(mapped).cleaning.support == (1, 2, 30)
    assert binding.source == "learned_residual"


def test_censoring_below_last_failure_preserves_relative_empirical_weights():
    # Five at risk after age 45. At 50: one completion, then two early censors.
    # At 150: one of two completes, then at 220 the last completes.
    durations = [(50 * M, True), (60 * M, False), (80 * M, False), (150 * M, True), (220 * M, True)]
    p, _ = projection()
    model = history(durations)
    law = model.predict("cleaning", U, hospital_id=HID, as_of=T, started_at=T - 45 * M)
    mapped, (binding,) = apply_cleaning_forecasts(p, model)
    native = bed(mapped).cleaning
    assert binding.native_hours == native and native.support == (1, 2, 3)
    weights = native.weights
    assert [w / sum(weights) for w in weights] == pytest.approx([0.2, 0.4, 0.4], abs=1e-15)
    assert [Fraction(w, weights[0]) for w in weights] == [
        Fraction(p) / Fraction(law.probabilities[0]) for p in law.probabilities
    ]


def test_newer_native_observation_or_inactive_effect_keeps_original_projection():
    p, _ = projection(cleaning(event_at=T - M, available_at=T - M))
    model = history([(120 * M, True)])
    kept, (binding,) = apply_cleaning_forecasts(p, model)
    assert kept is p and binding.reason == "newer_native_cleaning_observation"
    pending, _ = projection(cleaning(effect_state="planned", started_at=None))
    assert apply_cleaning_forecasts(pending, model) == (pending, ())
    with pytest.raises(ValueError, match="later than forecast origin"):
        apply_cleaning_forecasts(pending, history([], as_of=T + H))


def test_observed_native_residual_at_origin_is_retained_and_suffices_without_history():
    hybrid, (original,), _ = inputs()
    law = Distribution(support=(2, 3), weights=(7, 1))
    snap = original.model_copy(
        update={
            "beds": tuple(
                b.model_copy(update={"status": "cleaning", "cleaning": law})
                if b.bed_id == "dirty"
                else b
                for b in original.beds
            )
        }
    )
    p = project_network_commitments(state(cleaning()), hybrid, (snap,))
    kept, (binding,) = apply_cleaning_forecasts(p, history([]))
    assert binding.source == "native_residual" and binding.native_hours == law
    assert not binding.reason and binding.fit_as_of is None
    assert kept.staffing[0] == snap and bed(kept).provenance == bed(p).provenance
    assert codes(kept) == codes(p) - {("staffing", "residual_cleaning_estimate_required")}
    assert apply_cleaning_forecasts(kept, history([(55 * M, True)])) == (kept, (binding,))


@pytest.mark.parametrize("same_effect", [False, True])
def test_newer_native_residual_is_authoritative_only_for_same_active_effect(same_effect):
    row = cleaning(available_at=T - 45 * M, event_at=T - 45 * M)
    hybrid, (raw,), _ = inputs()
    dist = Distribution.point(3)
    beds = tuple(
        b.model_copy(
            update={
                "status": "cleaning",
                "cleaning": dist,
                "provenance": b.provenance.model_copy(
                    update={"obs_id": row.effect_id if same_effect else "unidentified"}
                ),
            }
        )
        if b.bed_id == "dirty"
        else b
        for b in raw.beds
    )
    s = raw.model_copy(update={"beds": beds})
    p = project_network_commitments(state(row), hybrid, (s,))
    mapped, (binding,) = apply_cleaning_forecasts(p, history([]))
    assert binding.native_hours == dist and mapped.staffing == (s,)
    if same_effect:
        assert binding.source == "native_residual"
        assert ("staffing", "residual_cleaning_estimate_required") not in codes(mapped)
    else:
        assert binding.reason == "newer_native_cleaning_observation"
        assert mapped is p
