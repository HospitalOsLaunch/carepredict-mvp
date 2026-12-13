"""Synthetic stand-in for a partner stay export, to exercise the chain end to end.

NOT real data. It imitates the shape of an E2 level-B extraction (local identifiers,
Europe/Paris timestamps with minutes, a few malformed rows) and is produced by a placement
process deliberately different from the twin's (random hosting thresholds, partial hosting
acceptance), so that the fidelity check is not tautological.

Site profiles (preregistered bench v2): A is the reference site; B is smaller with longer
downstream delays; C is larger with more elective admissions. B and C scale beds, arrivals
and delays of A, with arrival scales chosen so that occupancy stays close to A's (about 90 %).
Profile A draws exactly the same random numbers as before profiles existed, so its export is
byte-identical for a given seed.
"""

from __future__ import annotations

import csv
import datetime as dt
import heapq
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .contract import CAPACITY_REQUIRED, STAY_OPTIONAL, STAY_REQUIRED

LOCAL = ZoneInfo("Europe/Paris")
DESTINATION_MIX = {
    "UF2101": (0.62, 0.14, 0.06, 0.06, 0.07, 0.05),
    "UF2102": (0.42, 0.27, 0.05, 0.15, 0.04, 0.07),
    "UF2201": (0.78, 0.09, 0.05, 0.02, 0.04, 0.02),
    "UF2202": (0.70, 0.12, 0.08, 0.03, 0.05, 0.02),
    "UF3101": (0.85, 0.06, 0.04, 0.01, 0.03, 0.01),
}  # domicile, smr, had, ehpad, autre_etab, deces
NAMES = ("domicile", "smr", "had", "ehpad", "autre_etab", "deces")
UNITS = tuple(
    (code, beds, rate, elective, median, dict(zip(NAMES, DESTINATION_MIX[code], strict=True)))
    for code, beds, rate, elective, median in (
        # code, beds, ED arrivals/h (mean), electives/weekday, clinical median h
        ("UF2101", 28, 0.150, 2.0, 110),
        ("UF2102", 24, 0.115, 1.5, 150),
        ("UF2201", 30, 0.130, 4.0, 80),
        ("UF2202", 20, 0.080, 1.0, 95),
        ("UF3101", 16, 0.050, 2.5, 60),
    )
)
AVAL_MEDIAN_H = {"domicile": 4, "smr": 70, "had": 30, "ehpad": 120, "autre_etab": 40, "deces": 2}
DIURNAL = np.array(
    [0.45, 0.38, 0.32, 0.30, 0.30, 0.35, 0.50, 0.75, 1.05, 1.30, 1.45, 1.50,
     1.45, 1.40, 1.40, 1.38, 1.35, 1.32, 1.28, 1.20, 1.05, 0.90, 0.72, 0.56]
)  # fmt: skip
WEEKDAY = np.array([1.12, 1.03, 1.0, 1.0, 1.02, 0.92, 0.91])


@dataclass(frozen=True)
class SiteProfile:
    """Multipliers applied to the reference site A (1.0 everywhere for A)."""

    label: str
    description: str
    bed_scale: float = 1.0
    unscheduled_scale: float = 1.0  # emergency and transfer arrivals
    elective_scale: float = 1.0
    aval_scale: float = 1.0  # downstream delay after the medical discharge decision


PROFILES = {
    "A": SiteProfile("A", "profil actuel"),
    # 0.7 x beds and 1.5 x downstream delays: arrivals scaled down to keep occupancy near A's
    "B": SiteProfile(
        "B",
        "plus petit, aval plus long",
        bed_scale=0.7,
        unscheduled_scale=0.62,
        elective_scale=0.62,
        aval_scale=1.5,
    ),
    # 1.4 x beds and 1.5 x elective volume: emergency arrivals scaled to keep occupancy
    "C": SiteProfile(
        "C",
        "plus grand, plus de programmé",
        bed_scale=1.4,
        unscheduled_scale=1.36,
        elective_scale=1.5,
    ),
}


def site_units(
    profile: SiteProfile,
) -> tuple[tuple[str, int, float, float, float, dict[str, float]], ...]:
    """Units of a profile: code, beds, ED arrivals/h, electives/weekday, clinical median,
    destination mix. Bed counts stay distinct so that unit order (by capacity) does not
    depend on the pseudonymization key."""
    units = tuple(
        (
            code,
            round(beds * profile.bed_scale),
            rate * profile.unscheduled_scale,
            elective * profile.elective_scale,
            median,
            destinations,
        )
        for code, beds, rate, elective, median, destinations in UNITS
    )
    if len({beds for _, beds, *_ in units}) != len(units):
        raise ValueError("bed counts of a profile must be distinct")
    return units


def generate(
    output: Path, weeks: int = 16, seed: int = 7, profile: str = "A"
) -> dict[str, int | str]:
    if profile not in PROFILES:
        raise ValueError(f"unknown site profile {profile!r} (expected one of {sorted(PROFILES)})")
    site = PROFILES[profile]
    units = site_units(site)
    rng = np.random.default_rng(seed)
    # a Monday at midnight standard time (01:00 summer time), the grid of the twin
    start = dt.datetime(2025, 9, 1, tzinfo=dt.timezone(dt.timedelta(hours=1)))
    hours = 168 * weeks
    exits: list[list[int]] = [[] for _ in units]  # heap of exit hours per unit
    queue: list[tuple[int, int, int, float, int, str, int]] = []
    rows: list[list[str]] = []
    pid = 0

    def stamp(hour: int, minute: int) -> str:
        moment = start + dt.timedelta(hours=hour, minutes=minute)
        return moment.astimezone(LOCAL).isoformat()

    def free(u: int, hour: int) -> int:
        while exits[u] and exits[u][0] <= hour:
            heapq.heappop(exits[u])
        return units[u][1] - len(exits[u])

    def admit(u_req: int, u_host: int, arrival: int, hour: int, prov: str, clinical: int) -> None:
        nonlocal pid
        code, *_rest, destinations = units[u_req]
        names = list(destinations)
        dest = str(rng.choice(names, p=[destinations[n] for n in names]))
        if u_host != u_req:
            clinical = int(clinical * 1.1)
        aval = max(0, int(rng.lognormal(np.log(AVAL_MEDIAN_H[dest] * site.aval_scale), 0.7)))
        decision, exit_ = hour + clinical, hour + clinical + aval
        heapq.heappush(exits[u_host], exit_)
        pid += 1
        m = int(rng.integers(0, 60))
        # an extraction at the end of the period cannot know later decisions or exits
        known_exit = stamp(exit_, m) if exit_ < hours else ""
        known_decision = stamp(decision, m) if decision < hours else ""
        rows.append(
            [f"SEJ{pid:07d}", code, units[u_host][0], prov, stamp(arrival, m), stamp(hour, m),
             known_exit, dest, known_decision]
        )  # fmt: skip

    for hour in range(hours):
        day, hod = divmod(hour, 24)
        weekday = day % 7
        for u, (_code, _beds, rate, elective, median, _d) in enumerate(units):
            lam = rate * DIURNAL[hod] * WEEKDAY[weekday]
            for _ in range(int(rng.poisson(lam))):
                clinical = max(2, int(rng.lognormal(np.log(median), 0.6)))
                queue.append((hour, u, clinical, float(rng.uniform(3, 9)), 0, "urgences", 0))
            if rng.random() < 0.01 * site.unscheduled_scale:
                clinical = max(2, int(rng.lognormal(np.log(median), 0.6)))
                queue.append((hour, u, clinical, float(rng.uniform(3, 9)), 0, "transfert", 0))
            if weekday < 5 and 8 <= hod < 11:
                for _ in range(int(rng.poisson(elective / 3))):
                    clinical = max(2, int(rng.lognormal(np.log(median * 0.6), 0.5)))
                    if free(u, hour) > 0:
                        admit(u, u, hour, hour, "programme", clinical)
        waiting = []
        for item in queue:
            arrival, u, clinical, threshold, _, prov, _ = item
            if free(u, hour) > 0:
                admit(u, u, arrival, hour, prov, clinical)
                continue
            if hour - arrival >= threshold and rng.random() < 0.7:
                others = [v for v in range(len(units)) if v != u and free(v, hour) > 0]
                if others:
                    host = max(others, key=lambda v: free(v, hour))
                    admit(u, host, arrival, hour, prov, clinical)
                    continue
            waiting.append(item)
        queue = waiting
    malformed = 0
    for row in rows:
        if row[6] and rng.random() < 0.004:
            row[6], row[5] = row[5], row[6]  # exit before admission
            malformed += 1
    output.mkdir(parents=True, exist_ok=True)
    with (output / "sejours.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow((*STAY_REQUIRED, *STAY_OPTIONAL))
        writer.writerows(rows)
    with (output / "capacite.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(CAPACITY_REQUIRED)
        writer.writerows((code, beds) for code, beds, *_ in units)
    extraction_end = (start + dt.timedelta(hours=hours)).isoformat()
    (output / "extraction.json").write_text(json.dumps({"extraction_end": extraction_end}) + "\n")
    manifest = {
        "nature": "synthetic_stand_in_not_real_data",
        "profile": asdict(site),
        "weeks": weeks,
        "seed": seed,
        "stays": len(rows),
        "malformed_rows": malformed,
        "in_progress_at_extraction": sum(1 for row in rows if not row[6]),
        "still_waiting_at_end": len(queue),
    }
    (output / "MANIFEST.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return {"profile": profile, "stays": len(rows), "malformed_rows": malformed}
