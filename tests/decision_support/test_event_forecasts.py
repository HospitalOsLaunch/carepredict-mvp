"""Independent hand calculations for measured hourly outcomes and censored delays."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from hospitalos.operational.event_forecasts import EventForecastModel, EventRecord, visible_records

DAY = datetime(2026, 11, 2, 6, tzinfo=UTC)
ORIGIN = DAY + timedelta(days=7)


def hourly(target, value, i, **extra):
    start = DAY + timedelta(days=i)
    end = start + timedelta(hours=1)
    return EventRecord(
        **{
            "sample_id": f"{target}-{i}",
            "unit_id": "A",
            "target": target,
            "start": start,
            "end": end,
            "available_at": end,
            "value": value,
            **extra,
        }
    )


def delay(target, minutes, i, observed=True):
    start = DAY + timedelta(days=i)
    end = start + timedelta(minutes=minutes)
    return EventRecord(
        sample_id=f"episode-{i}",
        target=target,
        unit_id="A",
        start=start,
        end=end,
        available_at=end,
        observed=observed,
    )


def revise(row, **changes):
    return EventRecord.model_validate({**row.model_dump(), **changes})


@pytest.mark.parametrize(
    ("target", "values", "mean"),
    [
        ("arrivals", [0, 0, 3], 1),
        ("downstream", [0, 1, 2], 1),
        ("workload", [90.0, 100.5, 140.0], 330.5 / 3),
        ("reinforcement", [0, 1, 1], 2 / 3),
    ],
)
def test_hourly_law_support_and_fallback(target, values, mean):
    rows = [hourly(target, value, i) for i, value in enumerate(values)]
    # This negative control would change every forecast if hospital or unit pooling leaked.
    extra = [revise(r, hospital_id="outside") for r in rows] + [
        revise(r, unit_id="B") for r in rows
    ]
    model = EventForecastModel.fit(rows + extra, as_of=ORIGIN)
    exact = model.predict(target, "A", as_of=ORIGIN, at=ORIGIN)
    assert exact.stratum == "unit_hour" and exact.support == 3
    assert exact.mean == pytest.approx(mean)
    assert exact.model_dump()["mean"] == pytest.approx(mean)
    assert exact.cdf(max(values)) == 1 and exact.cdf(min(values) - 0.01) == 0
    fallback = model.predict(target, "A", as_of=ORIGIN, at=ORIGIN + timedelta(hours=1))
    assert fallback.stratum == "unit" and fallback.mean == exact.mean
    assert model.predict(target, "UNKNOWN", as_of=ORIGIN).status == "unavailable"
    assert model.predict(target, "A", as_of=ORIGIN, hospital_id="UNKNOWN").support == 0


@pytest.mark.parametrize("target", ["transport", "cleaning"])
def test_surviving_45_minutes_ties_and_trailing_censor(target):
    # Completed 30, two outcomes tied at 60 (one completion and one censor), censored at 90.
    # S(45)=3/4. P(T<=60|T>45)=1/3; no information about where the remaining 2/3 go.
    data = [
        delay(target, 30, 0),
        delay(target, 60, 1),
        delay(target, 60, 2, False),
        delay(target, 90, 3, False),
    ]
    model = EventForecastModel.fit(data, as_of=ORIGIN, min_samples=1)

    def forecast(age):
        return model.predict(target, "A", as_of=ORIGIN, started_at=ORIGIN - timedelta(minutes=age))

    dist = forecast(45)
    assert dist.values == (15.0,) and dist.probabilities == pytest.approx((1 / 3,))
    assert dist.support == 3 and dist.tail_after == 45
    assert dist.tail_probability == pytest.approx(2 / 3) and dist.mean is None
    assert dist.cdf(14) == 0 and dist.cdf(15) == pytest.approx(1 / 3)
    assert dist.cdf(45) == pytest.approx(1 / 3) and dist.cdf(46) is None
    assert forecast(60).support == 1 and forecast(60).tail_probability == 1
    assert forecast(90).status == "unavailable" and forecast(90).cdf(1) is None


def test_refresh_keeps_process_age_and_finite_mean_when_identified():
    m = EventForecastModel.fit(
        [delay("cleaning", t, i) for i, t in enumerate([20, 50, 80, 80])],
        as_of=ORIGIN,
        min_samples=1,
    )
    start = ORIGIN
    assert m.predict("cleaning", "A", as_of=start, started_at=start).mean == 57.5
    later = m.predict("cleaning", "A", as_of=start + timedelta(minutes=45), started_at=start)
    assert later.values == (5.0, 35.0) and later.mean == pytest.approx(25.0)


def test_versioned_receipts_as_of_and_immutable_support():
    r = hourly("arrivals", 1, 0)
    d = timedelta(days=1)
    correction = revise(r, revision=3, value=10.0, available_at=ORIGIN + d)
    old = revise(r, revision=2, value=4.0, available_at=ORIGIN + 2 * d)
    repeated = revise(r, available_at=ORIGIN + 3 * d)
    withdrawn = revise(r, revision=4, withdrawn=True, value=None, available_at=ORIGIN + 4 * d)
    records = [withdrawn, correction, repeated, old, r, r]

    def fit(cut):
        return EventForecastModel.fit(reversed(records), as_of=cut, min_samples=1)

    assert visible_records(records, as_of=ORIGIN) == (r,)
    first = fit(ORIGIN)
    assert first.records == (r,)
    assert first.predict("arrivals", "A", as_of=ORIGIN).mean == 1.0
    assert fit(ORIGIN + 3 * d).records == (correction,)
    assert fit(ORIGIN + 4 * d).records == ()
    with pytest.raises(ValueError, match="later than forecast"):
        fit(ORIGIN + d).predict("arrivals", "A", as_of=ORIGIN)
    with pytest.raises(ValueError, match="Conflicting"):
        fit_rows = [*records, revise(correction, value=9)]
        visible_records(fit_rows, as_of=ORIGIN + 2 * d)
    # Future contradictory revisions are outside the current information set.
    assert first.records == visible_records(
        [r, correction, revise(correction, value=9)], as_of=ORIGIN
    )


def test_within_unit_duplicate_slots_and_context_gates():
    r = hourly("workload", 15, 0, context="IDE", context_available_at=DAY)
    with pytest.raises(ValueError, match="Duplicate hourly"):
        visible_records([r, revise(r, sample_id="another")], as_of=ORIGIN)
    model = EventForecastModel.fit([r], as_of=ORIGIN, min_samples=1)
    with pytest.raises(ValueError, match="context"):
        model.predict("workload", "A", as_of=ORIGIN, context="IDE")
    with pytest.raises(ValueError, match="Context unavailable"):
        model.predict(
            "workload",
            "A",
            as_of=ORIGIN,
            context="IDE",
            context_available_at=ORIGIN + timedelta(seconds=1),
        )
    assert (
        model.predict(
            "workload", "A", as_of=ORIGIN, context="IDE", context_available_at=ORIGIN
        ).mean
        == 15.0
    )
    assert model.predict("workload", "A", as_of=ORIGIN).mean is None
    with pytest.raises(ValidationError):
        revise(r, context_available_at=DAY + timedelta(hours=2))


@pytest.mark.parametrize(
    ("target", "value"),
    [
        ("arrivals", 1.5),
        ("reinforcement", 2),
        ("workload", -1),
        ("downstream", float("inf")),
        ("reinforcement", True),
        ("arrivals", None),
    ],
)
def test_invalid_outcomes(target, value):
    with pytest.raises(ValidationError):
        hourly(target, value, 0)


def test_incomplete_interval_unusable_and_unknown_different_from_zero():
    r = hourly("arrivals", 0, 0)
    for bad in (
        {"end": DAY + timedelta(minutes=30)},
        {"observed": False},
        {"available_at": DAY},
        {"start": DAY.replace(tzinfo=None)},
    ):
        with pytest.raises(ValidationError):
            revise(r, **bad)
    empty = EventForecastModel.fit([], as_of=ORIGIN).predict("arrivals", "A", as_of=ORIGIN)
    assert empty.support == 0 and empty.mean is None and empty.tail_probability is None
    model = EventForecastModel.fit([r], as_of=ORIGIN, min_samples=1)
    assert model.predict("arrivals", "A", as_of=ORIGIN).mean == 0.0
    with pytest.raises(ValueError, match="Target must"):
        model.predict("arrivals", "A", as_of=ORIGIN, at=ORIGIN - timedelta(hours=1))


def test_censored_followup_corrected_only_after_observed_completion_receipt():
    row = delay("transport", 45, 0, False)
    end = row.start + timedelta(minutes=60)
    later = revise(
        row, end=end, available_at=end + timedelta(minutes=10), observed=True, revision=2
    )
    for cutoff, tail, mean in [(end, 1.0, None), (end + timedelta(minutes=10), 0.0, 60.0)]:
        fitted = EventForecastModel.fit([later, row, later], as_of=cutoff, min_samples=1)
        law = fitted.predict("transport", "A", as_of=cutoff, started_at=cutoff)
        assert law.tail_probability == tail and law.mean == mean


def test_probabilities_published_to_api_are_validated():
    from hospitalos.operational.event_forecasts import EventDistribution

    fields = {
        "status": "ok",
        "reason": "",
        "stratum": "unit",
        "support": 2,
        "values": (0.0, 1.0),
        "probabilities": (0.5, 0.5),
        "tail_probability": 0.0,
    }
    assert EventDistribution(**fields).model_dump(mode="json")["mean"] == 0.5
    with pytest.raises(ValidationError):
        EventDistribution(**{**fields, "probabilities": (0.4, 0.4)})
    with pytest.raises(ValidationError):
        EventDistribution(**{**fields, "values": (1.0, 0.0)})
