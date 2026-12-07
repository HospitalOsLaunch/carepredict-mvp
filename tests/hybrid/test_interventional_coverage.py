from dataclasses import replace

import pytest

from scripts.interventional_coverage import Nomination, coverage_report
from scripts.sequential_data import MECHANISMS


def rows(sites: int, branches: int = 1) -> list[Nomination]:
    return [
        Nomination(site, f"s{site}-e{branch}", 2, 1, mechanism)
        for site in range(sites)
        for branch in range(branches)
        for mechanism in MECHANISMS
    ]


def test_extra_branches_do_not_replace_distinct_calibration_sites() -> None:
    proposed = [Nomination(100, "query", 2, 1, "standard")]
    sparse = coverage_report(rows(5, 50), proposed)
    ready = coverage_report(rows(6), proposed)
    assert sparse["after_first_action"]["covered"] == 0
    assert ready["after_first_action"]["covered"] == 1
    assert sparse["nominations"][0]["calibration_sites_by_mechanism"] == dict.fromkeys(
        MECHANISMS, 5
    )


def test_denominator_includes_rejected_nominations_and_missing_mechanisms() -> None:
    proposals = [
        Nomination(100, "query", 2, 1, "standard"),
        Nomination(101, "second", 3, 2, "standard"),
        Nomination(102, "noop", 2, 1, "standard", proposed=False),
    ]
    report = coverage_report(rows(6), proposals)
    assert report["all"] == {
        "nominations": 2,
        "covered": 1,
        "rate": 0.5,
        "distinct_sites": 2,
        "parent_episodes": 2,
    }
    assert report["no_new_action_excluded"] == 1
    only_one_mechanism = [r for r in rows(6) if r.mechanism_family == "standard"]
    assert coverage_report(only_one_mechanism, proposals)["all"]["covered"] == 0


def test_rereads_and_wrong_chronology_are_rejected() -> None:
    proposal = Nomination(100, "query", 2, 1, "standard")
    with pytest.raises(ValueError, match="Duplicate"):
        coverage_report(rows(6), [proposal, proposal])
    with pytest.raises(ValueError, match="chronology"):
        coverage_report(rows(6), [replace(proposal, prior_actions=3)])
