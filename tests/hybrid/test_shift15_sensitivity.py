"""Independent controls for immediate-plan hindsight and realized prefix checks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import numpy as np
import pytest

from scripts.shift15_menu import menu, root, start
from scripts.shift15_metrics import Row
from scripts.shift15_policy import Planner
from scripts.shift15_sensitivity import _audit_row, _counts, _eligible, _integrate
from scripts.shift15_world import SMOKE, request


def test_integrate_counts_terminal_queue_once_and_excludes_future() -> None:
    world = np.ones((1, 2, 4, 3, 8))
    world[0, 1, :, 0, 0] += [1, 2, 3, 80]
    world[0, 1, :, 1, 0] -= 1
    delta = _integrate(world, np.array([15, 20, 10]), 3)
    assert delta.tolist() == [[[0, 0, 0], [135, -75, 0]]]


def test_hindsight_requires_same_immediate_plan_in_all_regimes() -> None:
    delta = np.zeros((20, 3, 5, 3))
    # Exactly 13 successes, 4 severe and 3 ties. +60 is allowed.
    delta[:13, :, 1:] = [-120, 60, 0]
    delta[13:17, :, 1:] = [-120, 61, 0]
    delta[12, 2, 2] = 0  # Too few successes in one regime.
    delta[17, 0, 3] = [-120, 61, 0]  # Fifth severe.
    assert _eligible(delta, [0, 1, 2, 3]) == [1]  # Fourth plan is delayed.
    delta[13, 0, 1] = [0, 0, 5000]  # Same event rates, negative mean gain.
    assert _eligible(delta, [0, 1, 2, 3]) == []


def test_distinguish_site_overlap_and_matching_choice() -> None:
    sites = [
        {"eligible": [2, 3], "robust": 2},
        {"eligible": [2], "robust": 1},
        {"eligible": [], "robust": 1},
        {"eligible": [2], "robust": 0},
    ]
    assert _counts(sites) == {
        "eligible_sites": 3,
        "eligible_plans": 4,
        "robust_sites": 3,
        "overlap_sites": 2,
        "matched_plans": 1,
        "sites": sites,
    }


def test_audit_rejects_history_rewrites_dropped_alerts_and_wrong_gain() -> None:
    req = request(SMOKE)
    plans = menu(req)
    starts = [start(req, p) for p in plans]
    last = starts.index(2)
    first = root(plans, plans[last])
    labels = [p.name for p in plans]
    stub = cast(Planner, SimpleNamespace(plans=plans, starts=starts, labels=labels))
    world = np.zeros((len(plans), 8, 3, 8))
    delta = np.zeros((len(plans), 3))
    row: Row = {
        "policy": "adaptive",
        "initial": first,
        "final": last,
        "changed_at": 2,
        "initial_label": labels[first],
        "final_label": labels[last],
        "delta": [0, 0, 0],
        "trace": [
            {
                "tick": t,
                "index": i,
                "choice": labels[i],
                "alerts": ["U0"] if t == 0 else [],
                "cumulative_alerts": ["U0"],
            }
            for t, i in enumerate([first] * 2 + [last] * 6)
        ],
    }
    _audit_row(row, stub, world, delta, 8)
    with pytest.raises(ValueError, match="Incorrect paired"):
        _audit_row(dict(row, delta=[-30, 0, 0]), stub, world, delta, 8)
    with pytest.raises(ValueError, match="revision"):
        _audit_row(dict(row, policy="robust"), stub, world, delta, 8)
    world[last, 1, 1, 6] = 1
    with pytest.raises(ValueError, match="prefix"):
        _audit_row(row, stub, world, delta, 8)
    world[last, 1, 1, 6] = 0
    row["trace"][-1]["cumulative_alerts"] = []
    with pytest.raises(ValueError, match="alert"):
        _audit_row(row, stub, world, delta, 8)
