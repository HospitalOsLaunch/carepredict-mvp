"""Descriptive support of proposed decisions, before selection or abstention.

Distinct sites and parent episodes are counted separately from branches. This
readiness heuristic is not a probability calibration or a safety guarantee.
Mechanism and pressure labels are evaluator metadata, never policy features.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from scripts.sequential_data import MECHANISMS, SequentialTransition


@dataclass(frozen=True)
class Nomination:
    site: int
    parent_id: str
    tick: int
    prior_actions: int
    mechanism_family: str
    pressure: str = "normal"
    proposed: bool = True


def _row(value: Nomination | SequentialTransition) -> Nomination:
    if isinstance(value, Nomination):
        return value
    return Nomination(
        value.site,
        value.parent_id,
        value.tick,
        value.prior_actions,
        value.mechanism_family,
        value.pressure,
        bool(value.action),
    )


def _cell(row: Nomination) -> tuple[int, str, str]:
    if row.tick < 0 or row.prior_actions < 0 or row.prior_actions > row.tick:
        raise ValueError("Invalid nomination chronology")
    prior = "first" if row.prior_actions == 0 else "second" if row.prior_actions == 1 else "later"
    return row.tick, prior, row.pressure


def coverage_report(
    calibration: Iterable[Nomination | SequentialTransition],
    nominations: Iterable[Nomination | SequentialTransition],
    *,
    minimum_sites: int = 6,
    mechanisms: tuple[str, ...] = MECHANISMS,
) -> dict[str, Any]:
    """Keep every proposed nomination, including proposals eventually rejected.

    A cell is ready only when each predeclared mechanism has ``minimum_sites``
    distinct calibration sites. More branches from one site cannot make it ready.
    First, second and subsequent interventions are reported separately.
    """
    if isinstance(minimum_sites, bool) or not isinstance(minimum_sites, int) or minimum_sites < 1:
        raise ValueError("Require a positive site count")
    if not mechanisms or len(mechanisms) != len(set(mechanisms)):
        raise ValueError("Require distinct predeclared mechanisms")
    support: dict[tuple[int, str, str], dict[str, set[int]]] = defaultdict(
        lambda: {m: set() for m in mechanisms}
    )
    parents: dict[tuple[int, str, str], set[str]] = defaultdict(set)
    for value in calibration:
        row = _row(value)
        cell = _cell(row)
        if row.mechanism_family not in mechanisms:
            raise ValueError("Calibration contains an undeclared mechanism")
        if row.proposed:
            support[cell][row.mechanism_family].add(row.site)
            parents[cell].add(row.parent_id)
    details: list[dict[str, Any]] = []
    excluded = 0
    seen = set()
    for value in nominations:
        row = _row(value)
        cell = _cell(row)
        if row.mechanism_family not in mechanisms:
            raise ValueError("Nomination contains an undeclared mechanism")
        identity = row.parent_id, row.tick, row.mechanism_family, row.pressure
        if identity in seen:
            raise ValueError("Duplicate nomination; rereading a bulletin is not new evidence")
        seen.add(identity)
        if not row.proposed:
            excluded += 1
            continue
        counts = {m: len(support[cell][m]) for m in mechanisms}
        details.append(
            {
                "site": row.site,
                "parent_id": row.parent_id,
                "tick": row.tick,
                "prior_actions": row.prior_actions,
                "stratum": cell[1],
                "pressure": row.pressure,
                "calibration_sites_by_mechanism": counts,
                "calibration_parent_episodes": len(parents[cell]),
                "covered": min(counts.values()) >= minimum_sites,
            }
        )

    def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        covered = sum(r["covered"] for r in rows)
        return {
            "nominations": len(rows),
            "covered": covered,
            "rate": covered / len(rows) if rows else None,
            "distinct_sites": len({r["site"] for r in rows}),
            "parent_episodes": len({r["parent_id"] for r in rows}),
        }

    return {
        "scope": "descriptive_interventional_support_not_risk_calibration",
        "minimum_sites_per_mechanism": minimum_sites,
        "required_mechanisms": list(mechanisms),
        "no_new_action_excluded": excluded,
        "all": summary(details),
        "after_first_action": summary([r for r in details if r["prior_actions"] > 0]),
        "by_intervention": {
            s: summary([r for r in details if r["stratum"] == s])
            for s in ("first", "second", "later")
        },
        "nominations": details,
    }
