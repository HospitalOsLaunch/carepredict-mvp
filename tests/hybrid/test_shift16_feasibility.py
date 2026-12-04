import numpy as np
import pytest

from scripts.shift15_policy import REGIMES
from scripts.shift16_feasibility import DRAWS, HORIZONS, aggregate, screen, site_rows
from scripts.shift16_world import SMOKE


def test_same_plan_must_pass_in_every_regime() -> None:
    delta = np.zeros((32, 3, 3, 3))
    for i in range(3):
        delta[:, i, i, 0] = -60
    cells = screen(delta, ["a", "b", "c"])
    assert all(cells[g]["eligible"] == 1 for g in REGIMES)
    assert cells["all"]["eligible"] == 0 and cells["all"]["best_min_success"] is None


def test_strict_local_loss_and_joint_success_thresholds() -> None:
    delta = np.zeros((32, 3, 2, 3))
    delta[:21, :, 0] = [-120, 60, 0]
    delta[:20, :, 1] = [-120, 60, 0]
    cell = screen(delta, ["a", "b"])["all"]
    assert cell["positive_limited"] == 2
    assert cell["eligible_plans"] == ["a"] and cell["best_min_success"] == 21 / 32
    delta[:7, 1, 0] = [-120, 61, 0]
    cell = screen(delta, ["a", "b"])["all"]
    assert cell["positive"] == 2 and cell["positive_limited"] == 1
    assert cell["eligible"] == 0 and cell["best_min_success"] == 20 / 32


def test_nested_immediate_menus_on_same_smoke_controls() -> None:
    assert list(DRAWS) == list(range(1000, 1032))
    row = site_rows(SMOKE, range(1000, 1002))
    summary = aggregate({SMOKE: row})
    for h in HORIZONS:
        for regime in ("all", *REGIMES):
            a, b = (row[h][width][regime] for width in ("narrow", "wide"))
            assert (a["options"], b["options"]) == (31, 79)
            assert set(a["eligible_plans"]) <= set(b["eligible_plans"])
            for k, n in summary[h]["wide"][regime]["plans"].items():
                assert a[k] <= b[k] == n
                assert summary[h]["wide"][regime]["sites"][k] == int(n > 0)


def test_reject_bad_evidence() -> None:
    with pytest.raises(ValueError, match="unique"):
        screen(np.zeros((32, 3, 2, 3)), ["a", "a"])
    with pytest.raises(ValueError, match="finite"):
        screen(np.full((32, 3, 1, 3), np.nan), ["a"])
    with pytest.raises(ValueError, match="Empty"):
        aggregate({})
