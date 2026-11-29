"""Independent holdout meter and explicit right-edge/censoring conventions."""

import numpy as np
import pytest

from scripts.evaluate_occupied_staffing import H
from scripts.evaluate_patient_placement import (
    Forecast,
    Person,
    Truth,
    installations,
    meter,
    origin,
    physical_costs,
    scores,
)


def test_nonpreemptive_assignment_and_continuous_completion() -> None:
    spec = origin(31, 4, 0)  # beds at +60 and +0, two known patients
    surprise = Person("unexpected", 60, 5, True, (45, 20), 24)
    arrivals = (*spec.patients, surprise)
    truth = Truth(arrivals, {p.id: 80 for p in arrivals}, np.zeros((3, 2, H), int), True)
    # At minute 60 the first assigned patient is in transit. The surprise takes the
    # other bed as soon as the shared conveyance returns, ahead of the other waiter.
    assert installations(spec, truth) == {"known-0": 80, "unexpected": 160}
    _, admitted, _, _, waited, _ = meter(spec, truth)
    assert list(admitted) == [0, 0, 1, 1]
    assert waited[-1] == sum(spec.patients[1].care) + spec.patients[1].task


def test_score_keeps_uninstalled_and_late_patients_and_grid_boundary() -> None:
    spec = origin(31, 3, 0)
    a, b = spec.patients
    truth = Truth((a, b), {a.id: 140, b.id: 20}, np.zeros((3, 2, H), int), False)
    measured = meter(spec, truth)
    ends, admissions, care, continuous, waiting, cost = measured
    assert ends == {a.id: 200}
    assert admissions.sum() == 0 and waiting[-1] == sum(a.care + b.care) + a.task + b.task
    assert np.all(cost == cost[0])
    # Forty minutes of care actually delivered in the last hour, plus one admission task.
    np.testing.assert_allclose(
        continuous[:, -1] - care[:, -1], np.array(a.care) * (40 / 60) + [a.task, 0]
    )
    # At the minute clock: donor deficit 18*4; B last hour 38 1/3 IDE;
    # waiting 68*200/60 + 58*4, and just the second patient still owes a task.
    np.testing.assert_allclose(physical_costs(spec, truth, ends, continuous), [589] * 3)
    fc = Forecast(0, False, False, {}, np.zeros(H), care, waiting, ())
    summary = scores(spec, truth, measured, fc)["known"]
    assert len(summary) == 2 and not any(p["answered"] for p in summary)
    assert [p["mae_capped_physical_min"] for p in summary] == [40, 0]
    assert [p["uninstalled_at_physical_H4"] for p in summary] == [False, True]


def test_probabilistic_score_uses_every_threshold() -> None:
    spec = origin(31, 1, 0)
    patient = spec.patients[0]
    truth = Truth((patient,), {patient.id: 20}, np.zeros((3, 2, H), int), True)
    measured = meter(spec, truth)
    fc = Forecast(
        0,
        True,
        True,
        {patient.id: np.array([0, 0.25, 0.75, 1])},
        measured[1],
        measured[2],
        measured[4],
        (),
    )
    (out,) = scores(spec, truth, measured, fc)["known"]
    assert out["rps"] == pytest.approx(0.03125)
    assert out["mae_capped_h"] == 0 and out["mae_capped_physical_min"] == 40
