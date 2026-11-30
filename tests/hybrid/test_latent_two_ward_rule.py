from __future__ import annotations

import numpy as np

from scripts.latent_jepa_loan import KEEP, Outcome
from scripts.latent_two_ward_rule import change, interval, two_ward_choice


def test_joint_donor_event_uses_paired_draws_and_distinguishes_both_queues() -> None:
    zero = np.zeros(10)
    base = Outcome(zero + 100, np.arange(10, dtype=np.float64) + 50, zero + 200)
    receiver = base.receiver_wait - 50
    donor_wait = np.array([31.0, 31.0, *([0.0] * 8)])
    care = np.array([0.0, 0.0, 16.0, *([0.0] * 7)])
    plan = Outcome(receiver, base.donor_peak + care, base.network_wait - 50 + donor_wait)
    delta = change(plan, base)
    assert np.array_equal(delta.donor_wait, donor_wait)
    assert (delta.donor_wait > 30).mean() == 0.2
    assert (delta.care_peak > 15).mean() == 0.1
    assert delta.donor_event.mean() == 0.3
    assert two_ward_choice({"loan": plan, KEEP: base}) == KEEP
    # At the declared cap, overlapping adverse outcomes count once per matched future.
    plan = Outcome(receiver, base.donor_peak + np.roll(care, -1), plan.network_wait)
    assert two_ward_choice({"loan": plan, KEEP: base}) == "loan"


def test_native_ties_and_receiver_loss_preserve_the_roster() -> None:
    base = Outcome(np.ones(4) * 60, np.ones(4) * 20, np.ones(4) * 100)
    tie = Outcome(base.receiver_wait - 20, base.donor_peak, base.network_wait.copy())
    receiver_worse = Outcome(base.receiver_wait + 1, base.donor_peak, base.network_wait - 5)
    donor_worse = Outcome(base.receiver_wait - 5, base.donor_peak, base.network_wait + 1)
    assert two_ward_choice({"tied": tie, KEEP: base, "r": receiver_worse, "d": donor_worse}) == KEEP
    safe = Outcome(base.receiver_wait - 20, base.donor_peak + 15, base.network_wait - 10)
    assert two_ward_choice({"b": safe, "a": safe, KEEP: base}) == "a"


def test_feasible_risk_weights_shifts_and_keeps_pairs_together() -> None:
    den = np.array([4.0, 36.0])
    diff = np.array([-2.0, 0.0])
    draws = np.array([[0, 1], [1, 1], [0, 0]])
    result = interval(diff, den, draws)
    assert result is not None and result["estimate"] == -0.05
    assert interval(diff, den * 0, draws) is None
