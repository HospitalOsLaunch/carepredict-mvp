import numpy as np

from scripts.shift15_feasibility import diagnose
from scripts.shift15_followup import measures


def test_a_different_action_per_regime_is_not_one_robust_action() -> None:
    delta = np.zeros((32, 3, 3, 3))
    for i in range(3):
        delta[:, i, i, 0] = -30
    d = diagnose(delta)
    assert d["each_regime_has_an_option"]
    assert d["all_criteria"] == 0 and d["best_min_success_among_positive_limited"] is None
    delta[:, :, 0, 0] = -30
    assert diagnose(delta)["all_criteria"] == 1


def test_strict_gain_and_local_loss_limit_apply_together() -> None:
    delta = np.zeros((32, 3, 1, 3))
    delta[:20] = [-120, 60, 0]
    d = diagnose(delta)
    assert d["positive_and_limited_all"] == 1 and d["all_criteria"] == 0
    assert d["best_min_success_among_positive_limited"] == 20 / 32
    delta[20] = [-120, 60, 0]
    assert diagnose(delta)["all_criteria"] == 1
    delta[:7] = [-120, 61, 0]
    assert diagnose(delta)["positive_and_limited_all"] == 0


def test_repeat_counts_abstention_in_mean_only() -> None:
    hold = {"final": 0, "changed_at": None, "delta": [0, 0, 0]}
    assert measures([hold])["success_given_action"] is None
    m = measures([hold, {"final": 1, "changed_at": 2, "delta": [-135, 75, 0]}])
    assert m["gain"] == 30 and m["changes"] == 1
    assert m["severe_given_action"] == 1 and m["success_given_action"] == 0
