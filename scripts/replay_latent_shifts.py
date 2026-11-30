"""In situ factual replay and scoring of frozen H4 and H8 forecasts.

predict emits simulated decisions at the declared origin. score also accepts archived
cockpit GET responses (one JSON object per line), without running a model. For live
results use server delivery time, the earliest possible time available to the recipient.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Self

import numpy as np
import torch
from pydantic import Field, field_validator, model_validator

from hospitalos.latent_world import learning
from hospitalos.latent_world.outcomes import Followup, check_grid
from hospitalos.latent_world.scenario_archive import bundle_id
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import explore, heads
from hospitalos.operational.contract import Closed, Identifier, instant

TARGETS = ("waiting", "occupied", "nursing_backlog_minutes")
ROOT = Path(learning.__file__).parent


class Truth(Closed):
    hospital_id: Identifier
    origin_at: datetime
    frames: Annotated[tuple[Followup, ...], Field(min_length=8, max_length=16)]
    # Ground truth at the decision, which can become known after issuance. Never passed to predict.
    forecast_id: Identifier | None = None
    bundle_id: Identifier | None = None
    executed_plan_id: Identifier | None = None
    origin_observation: Followup | None = None
    new_action_during_followup: bool | None = Field(strict=True)

    @field_validator("origin_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        return instant(value)

    @model_validator(mode="after")
    def span(self) -> Self:
        if self.bundle_id is not None and self.forecast_id is None:
            raise ValueError("A versioned outcome requires the sealed forecast_id")
        if self.origin_observation is not None and self.origin_observation.at != self.origin_at:
            raise ValueError("Independent initial observation must refer to the decision instant")
        if (
            self.executed_plan_id is not None
            and self.new_action_during_followup is not None
            and ((self.executed_plan_id != "no_op") != self.new_action_during_followup)
        ):
            raise ValueError("Executed plan conflicts with the declared exposure")
        check_grid(self.origin_at, self.frames)
        return self


def jsonlines(path: Path) -> list[dict[str, Any]]:
    with path.open() as f:
        return [json.loads(s) for s in f if s.strip()]


def digest(obj: Any) -> str:
    raw = json.dumps(obj, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def forecast(origins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    checkpoint = (ROOT / "synthetic_initial.pt").read_bytes()
    pack = learning.decode_blob(checkpoint)
    net = learning.load_net(pack["weights"])
    coeff = heads()
    # Match the content-addressed archive: the trainable tensors, excluding optimizer/replay state.
    state_hash = hashlib.sha256(learning.encode_blob(pack["weights"])).hexdigest()
    issued = []
    last: dict[str, datetime] = {}
    seen: set[tuple[str, datetime, int]] = set()
    for body in origins:
        request = ScenarioRequest.model_validate(body)
        origin = request.origin
        prev = last.get(origin.hospital_id)
        identity = (origin.hospital_id, origin.at, request.steps)
        if (prev is not None and origin.at < prev) or identity in seen:
            raise ValueError(
                "Site decision times must be strictly increasing; duplicate or out of order"
            )
        last[origin.hospital_id] = origin.at
        seen.add(identity)
        if origin.at < datetime.fromisoformat(pack["trained_until"]):
            raise ValueError("Forecast predates the frozen graph")
        factual = request.model_copy(update={"generate_plans": False, "plans": ()})
        result = explore(factual, net, 0, coeff)
        keep = result["plans"][0]
        limits = [
            [
                request.thresholds[w.id].queue_patients,
                request.thresholds[w.id].occupied_fraction * w.beds,
                request.thresholds[w.id].outstanding_nursing_minutes,
            ]
            for w in origin.wards
        ]
        initial = [
            [getattr(origin.history[-1].wards[w.id], k) for k in TARGETS] for w in origin.wards
        ]
        issued.append(
            {
                "hospital_id": origin.hospital_id,
                "origin_at": origin.at.isoformat(),
                "observed_at": origin.history[-1].at.isoformat(),
                "issued_at": origin.at.isoformat(),
                "issue_clock": "simulated_decision",
                "target_times": result["target_times"],
                "unit_ids": result["unit_ids"],
                "input_sha256": digest(body),
                "graph_sha256": state_hash,
                "heads_sha256": digest(coeff),
                "limits": limits,
                "initial": initial,
                "risks": keep["risks"],
                "first": keep["first_incident_mass"],
                "no_new": keep["no_new_incident_probability"],
            }
        )
    return issued


@dataclass
class ScoreTotals:
    counts: Counter[str]
    lead_to_endpoint: list[float]
    lead_to_start: list[float]
    risk_loss: list[np.ndarray]
    persistence_loss: list[np.ndarray]
    live_windows: list[dict[str, Any]] = field(default_factory=list)


def timestamp(value: str) -> datetime:
    return instant(datetime.fromisoformat(value))


def score_one(
    row: dict[str, Any], truth: Truth, issue: datetime | None, totals: ScoreTotals
) -> None:
    ids = row["unit_ids"]
    frames = truth.frames
    if any(set(f.wards) != set(ids) for f in frames) or (
        truth.origin_observation is not None and set(truth.origin_observation.wards) != set(ids)
    ):
        raise ValueError("Independent labels must cover the forecast units exactly")
    ends = [f.at for f in frames]
    if "target_times" in row and [timestamp(t) for t in row["target_times"]] != ends:
        raise ValueError("Target instants must match factual measurements exactly")
    counts = totals.counts
    if issue is None:
        # The historical v1 file did not record issuance. It cannot prove any lead time.
        counts["unknown_issue_time"] += 1
        return
    starts = [truth.origin_at, *ends[:-1]]
    past = np.array([end <= issue for end in ends])
    prospective = np.array([start >= issue for start in starts])
    counts["past_slots"] += int(past.sum())
    counts["straddling_slots"] += int((~past & ~prospective).sum())
    counts["prospective_slots"] += int(prospective.sum())
    if past.all():
        counts["fully_elapsed_windows"] += 1
        return

    def readings(frame: Followup) -> np.ndarray:
        return np.asarray([[getattr(frame.wards[uid], k) for k in TARGETS] for uid in ids])

    limits = np.asarray(row["limits"])
    last_known = np.asarray(row["initial"])
    risks = np.asarray(row["risks"])
    first_mass = np.asarray(row["first"])
    expected = (len(ends), len(ids), len(TARGETS))
    if (
        limits.shape != expected[1:]
        or last_known.shape != expected[1:]
        or risks.shape != expected
        or first_mass.shape != expected
        or not np.isfinite(risks).all()
        or not np.isfinite(first_mass).all()
        or np.any((risks < 0) | (risks > 1))
        or np.any(first_mass < 0)
        or not 0 <= row["no_new"] <= 1
        or not np.isclose(first_mass.sum() + row["no_new"], 1.0, rtol=0, atol=1e-6)
    ):
        raise ValueError("Malformed sealed forecast or invalid first-incident probability mass")
    high = np.stack([readings(f) >= limits for f in frames])
    persisted = (last_known >= limits).astype(float)
    # The levels at 10:30 are forecastable from 10:07 even when the onset interval straddles 10:07.
    squared_error = (risks[~past] - high[~past]) ** 2
    totals.risk_loss.append(squared_error.mean(axis=(0, 1)))
    totals.persistence_loss.append(((persisted - high[~past]) ** 2).mean(axis=(0, 1)))
    counts["windows_with_future_levels"] += 1
    if (
        row.get("mode") == "live"
        and truth.forecast_id is not None
        and truth.bundle_id is not None
        and truth.executed_plan_id is not None
        and (truth.forecast_id, truth.bundle_id) == (row["forecast_id"], row["bundle_id"])
    ):
        totals.live_windows.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "hospital_id",
                        "forecast_id",
                        "bundle_id",
                        "graph_sha256",
                        "heads_sha256",
                        "calibration_sha256",
                        "model_version",
                        "executed_plan_id",
                        "controls_sha256",
                        "input_sha256",
                        "flow_readout",
                        "graph_available_at",
                        "origin_at",
                        "issued_at",
                    )
                },
                "horizon_hours": len(ends) // 2,
                "slots_per_unit": int((~past).sum()),
                "units": {
                    uid: {
                        "mean_probability": risks[~past, i].mean(axis=0).tolist(),
                        "observed_frequency": high[~past, i].mean(axis=0).tolist(),
                        "brier": squared_error[:, i].mean(axis=0).tolist(),
                    }
                    for i, uid in enumerate(ids)
                },
            }
        )
    # The model predicts the *first* onset in its grid. Probability mass on older slots
    # cannot support a later alert; later recurrences require a different prediction.
    mass = first_mass * prospective[:, None, None]
    p = float(mass.sum())
    # Prefer the explicit no-onset mass for a complete grid: ties at the cutoff are exact.
    if prospective.all():
        p = 1.0 - float(row["no_new"])
    flagged = p >= 0.5
    counts["prospective_first_alerts"] += int(flagged)
    observed = timestamp(row.get("observed_at", row["origin_at"]))
    if truth.origin_observation is not None:
        initial_high = readings(truth.origin_observation) >= limits
    elif observed == truth.origin_at:
        # Synchronous v1/v2 starts have an observed physical state at the origin.
        initial_high = last_known >= limits
    else:
        # Neither the earlier stock nor the ensemble mean is independent truth at the decision.
        counts["missing_initial_truth_for_onset"] += 1
        counts["unresolved_first_alerts"] += int(flagged)
        return
    onset = high & ~np.concatenate([initial_high[None], high[:-1]])
    slots = np.flatnonzero(onset.any(axis=(1, 2)))
    if slots.size:
        h = int(slots[0])
        if past[h]:
            counts["first_already_occurred"] += 1
            # A later *first* onset forecast is wrong even if a second episode really occurs.
            counts["false_alert"] += int(flagged)
            return
        if not prospective[h]:
            counts["first_straddled_issue"] += 1
            counts["unresolved_first_alerts"] += int(flagged)
            return
    if not prospective.any():
        counts["no_fully_prospective_slot"] += 1
        return
    top = int(np.argmax(np.r_[mass.ravel(), max(0.0, 1.0 - p)]))
    guess = np.unravel_index(top, mass.shape) if top < mass.size else None
    counts["prospective_onset_windows"] += 1
    quiet = not initial_high.any() and not high.any()
    counts["entirely_quiet"] += int(quiet)
    counts["false_in_quiet"] += int(quiet and flagged)
    if not slots.size:
        counts["no_new"] += 1
        counts["false_alert"] += int(flagged)
        return
    h = int(slots[0])
    counts["incident"] += 1
    exact = bool(guess is not None and guess[0] == h and onset[guess])
    unit_hit = bool(guess is not None and onset[h, guess[1]].any())
    counts["exact_given_incident"] += int(exact)
    counts["unit_given_incident"] += int(unit_hit)
    counts["true_alert"] += int(flagged)
    counts["true_alert_correct_first_unit"] += int(flagged and unit_hit)
    counts["true_alert_correct_first_unit_resource_slot"] += int(flagged and exact)
    counts["missed"] += int(not flagged)
    if flagged:
        # True onset is interval-censored. Report both bounds relative to the emission.
        totals.lead_to_endpoint.append((ends[h] - issue).total_seconds() / 60)
        totals.lead_to_start.append((starts[h] - issue).total_seconds() / 60)


def from_archive(result: dict[str, Any], arm_id: str = "no_op") -> dict[str, Any]:
    """Extract a sealed arm, retaining the decision and availability clocks."""
    if "forecast_id" not in result or result.get("mode") not in {"replay", "live"}:
        raise ValueError("Require a sealed live or replay scenario response")
    reference = [plan for plan in result["plans"] if plan["id"] == arm_id]
    if len(reference) != 1:
        raise ValueError("Expected exactly one matching sealed arm")
    keep = reference[0]
    if arm_id != "no_op" and not keep.get(
        "executable_at_issue", keep.get("available_to_recommend")
    ):
        raise ValueError("Executed plan had elapsed at issue")
    if result["mode"] == "live":
        # Server delivery is an optimistic bound on receipt by the user.
        effective_issue = result.get("delivered_at")
        if effective_issue is not None and timestamp(effective_issue) < timestamp(
            result["issued_at"]
        ):
            raise ValueError("Scenario delivery precedes issuance")
        clock = "live_server_delivery"
    else:
        effective_issue = result["issued_at"]
        clock = "simulated_decision"
    components = {k: result.get(k) for k in ("graph_sha256", "heads_sha256", "calibration_sha256")}
    binding = ("heads_reference_graph_sha256", "heads_trained_until", "heads_available_at")
    if any(k in result for k in binding) and (
        not all(isinstance(result.get(k), str) for k in binding)
        or result[binding[0]] != components["graph_sha256"]
        or not timestamp(result["graph_available_at"])
        <= timestamp(result[binding[1]])
        <= timestamp(result[binding[2]])
        <= timestamp(result["decision_at"])
    ):
        raise ValueError("Fitted heads are incompatible with the graph or the decision cutoff")
    if result.get("bundle_id") is not None:
        hashes = list(components.values())
        if any(
            not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v)
            for v in hashes
        ) or result["bundle_id"] != bundle_id(
            result["graph_sha256"], result["heads_sha256"], result["calibration_sha256"]
        ):
            raise ValueError("Bundle identity does not match the sealed component hashes")
    return {
        **components,
        "mode": result["mode"],
        "forecast_id": result["forecast_id"],
        "bundle_id": result.get("bundle_id"),
        "model_version": result.get("model_version"),
        "input_sha256": result.get("input_sha256"),
        "flow_readout": result.get("flow_readout"),
        "graph_available_at": result.get("graph_available_at"),
        "executed_plan_id": arm_id,
        "controls_sha256": digest(
            [keep.get("moves", []), keep.get("cleaning_priority"), keep.get("departure_offers", [])]
        ),
        "hospital_id": result["hospital_id"],
        "origin_at": result["decision_at"],
        "observed_at": result["observed_at"],
        "issued_at": effective_issue,
        "issue_clock": clock,
        "target_times": result["target_times"],
        "unit_ids": result["unit_ids"],
        "limits": result["limits"],
        "initial": result["observed_state"],
        "risks": keep["risks"],
        "first": keep["first_incident_mass"],
        "no_new": keep["no_new_incident_probability"],
    }


def score(
    issued: list[dict[str, Any]],
    labels: list[dict[str, Any]],
    *,
    all_issues: bool = False,
    strict_live: bool = False,
) -> dict[str, Any]:
    """Fix the cohort before seeing outcomes. Bind active exposures to their issuing archive."""
    keys = set()
    forecasts = []
    archive_versions: dict[str, set[str | None]] = defaultdict(set)
    archive_scopes = {}
    scopes: Counter[tuple[str, datetime, datetime, tuple[str, ...]]] = Counter()
    for source in issued:
        row = {**from_archive(source), "source_archive": source} if "plans" in source else source
        sealed = "plans" in source
        if strict_live and not (
            sealed
            and row["mode"] == "live"
            and row["bundle_id"]
            and row["issued_at"]
            and row["graph_available_at"]
            and type(row["model_version"]) is int
        ):
            raise ValueError("Strict live evaluation requires a delivered, versioned live archive")
        origin = timestamp(row["origin_at"])
        if (
            row.get("graph_available_at") is not None
            and timestamp(row["graph_available_at"]) > origin
        ):
            raise ValueError("Graph became available after the forecast decision")
        issue = timestamp(row["issued_at"]) if row.get("issued_at") is not None else None
        if issue is not None and (
            issue < origin or timestamp(row.get("observed_at", row["origin_at"])) > origin
        ):
            raise ValueError("Require measurement <= origin <= issuance")
        times = [timestamp(t) for t in row.get("target_times", [])]
        if "target_times" in row and (
            len(times) not in (8, 16)
            or times != [origin + timedelta(minutes=30 * i) for i in range(1, len(times) + 1)]
        ):
            raise ValueError("Invalid archived target instants")
        end = times[-1] if times else origin + timedelta(hours=4)
        units = tuple(sorted(row.get("unit_ids", ())))
        if len(set(units)) != len(units):
            raise ValueError("Duplicate forecast unit")
        scope = row["hospital_id"], origin, end, units
        scopes[scope] += 1
        fid = row["forecast_id"] if sealed else None
        bundle = row["bundle_id"] if sealed else None
        if sealed:
            if not isinstance(fid, str) or not fid:
                raise ValueError("A sealed forecast requires a nonempty forecast_id")
            if bundle in archive_versions[fid]:
                raise ValueError("Duplicate sealed forecast identity")
            archive_versions[fid].add(bundle)
            archive_scopes[(fid, bundle)] = scope
        key = (scope, issue, fid, bundle)
        if key in keys:
            raise ValueError("Duplicate forecast for the same site, origin and issuance")
        keys.add(key)
        forecasts.append((row["hospital_id"], origin, issue, end, row))

    # No target or label availability is used to select the primary cohort.
    forecasts.sort(
        key=lambda x: (
            x[0],
            x[1],
            x[2] is None,
            x[2],
            -x[3].timestamp(),
            x[4].get("forecast_id") or "",
            x[4].get("bundle_id") or "",
        )
    )
    known_origins = {(site, origin, end) for site, origin, _, end, _ in forecasts}
    selected = []
    next_start: dict[str, datetime] = {}
    for site, origin, issue, end, row in forecasts:
        if all_issues or site not in next_start or origin >= next_start[site]:
            selected.append((site, origin, issue, end, row))
            next_start[site] = end
    truths = {}
    for raw in labels:
        y = Truth.model_validate(raw)
        window = y.hospital_id, y.origin_at, y.frames[-1].at
        label_units = tuple(sorted(y.frames[0].wards))
        label_scope = (*window, label_units)
        if window not in known_origins or label_scope in truths:
            raise ValueError("Unmatched or duplicate truth for forecast target instants")
        if label_scope not in scopes or any(
            tuple(sorted(f.wards)) != label_units for f in y.frames
        ):
            raise ValueError("Independent labels must cover the forecast units exactly")
        if y.forecast_id is not None:
            versions = archive_versions.get(y.forecast_id, set())
            if y.bundle_id is None and len(versions) > 1:
                raise ValueError("Ambiguous forecast_id across versions: supply bundle_id")
            expected = y.bundle_id if y.bundle_id is not None else next(iter(versions), None)
            if archive_scopes.get((y.forecast_id, expected)) != label_scope:
                raise ValueError("Unmatched forecast_id, bundle_id or scope in factual outcome")
        truths[label_scope] = y
    totals = ScoreTotals(Counter(), [], [], [], [])
    matched = 0
    for site, origin, issue, end, row in selected:
        scope = site, origin, end, tuple(sorted(row.get("unit_ids", ())))
        followup = truths.get(scope)
        if followup is not None:
            counts = totals.counts
            if followup.forecast_id is not None and (
                "source_archive" not in row
                or followup.forecast_id != row.get("forecast_id")
                or (followup.bundle_id is not None and followup.bundle_id != row.get("bundle_id"))
            ):
                counts["unscored_different_archive"] += 1
                continue
            matched += 1
            action = followup.new_action_during_followup
            clock = row.get("issue_clock", "explicit_issue" if issue else "unknown_clock")
            if clock not in {
                "live_server_delivery",
                "simulated_decision",
                "explicit_issue",
                "unknown_clock",
            }:
                raise ValueError("Unrecognized issue clock")
            counts["matched_" + clock] += 1
            counts[
                "new_action_unknown"
                if action is None
                else ("new_action_yes" if action else "new_action_no")
            ] += 1
            if action is None and followup.executed_plan_id is None:
                counts["exposure_unknown_descriptive"] += 1
                continue
            if strict_live and (
                followup.forecast_id is None
                or followup.bundle_id is None
                or followup.executed_plan_id is None
            ):
                counts["unscored_unbound_followup"] += 1
                continue
            if followup.forecast_id is None and scopes[scope] > 1 and "source_archive" in row:
                counts["unscored_ambiguous_archive"] += 1
                continue
            if followup.executed_plan_id not in (None, "no_op"):
                if "source_archive" not in row:
                    raise ValueError("An active exposure needs a sealed plan forecast")
                row = from_archive(row["source_archive"], str(followup.executed_plan_id))
                counts["matched_executed_arm"] += 1
            elif action is True:
                counts["unscored_unspecified_active_exposure"] += 1
                continue
            score_one(row, followup, issue, totals)
    return {
        "cohort": "all_issues_descriptive" if all_issues else "disjoint_archived_horizons_by_site",
        "issued": len(issued),
        "selected": len(selected),
        "overlapping_issues_excluded": len(issued) - len(selected),
        "matched_truth": matched,
        "scored": totals.counts["windows_with_future_levels"],
        "missing_truth": len(selected) - matched,
        "counts": dict(totals.counts),
        "strict_live": strict_live,
        "versioned_live_windows": totals.live_windows,
        "first_possible_lead_minutes_median": float(np.median(totals.lead_to_start))
        if totals.lead_to_start
        else None,
        "first_observed_lead_minutes_median": float(np.median(totals.lead_to_endpoint))
        if totals.lead_to_endpoint
        else None,
        "mean_site_window_brier": np.mean(totals.risk_loss, axis=0).tolist()
        if totals.risk_loss
        else None,
        "persistence_brier": np.mean(totals.persistence_loss, axis=0).tolist()
        if totals.persistence_loss
        else None,
        "resources": TARGETS,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    subs = ap.add_subparsers(dest="mode", required=True)
    pred = subs.add_parser("predict")
    pred.add_argument("origins", type=Path)
    pred.add_argument("forecasts", type=Path)
    verify = subs.add_parser("score")
    verify.add_argument("forecasts", type=Path)
    verify.add_argument("outcomes", type=Path)
    verify.add_argument("summary", type=Path)
    verify.add_argument(
        "--strict-live",
        action="store_true",
        help="Require live archives and exact forecast, executed arm and component identities",
    )
    verify.add_argument(
        "--all-issues",
        action="store_true",
        help="Descriptive metrics for every issuance, including overlapping windows",
    )
    a = ap.parse_args()
    if a.mode == "predict":
        torch.set_num_threads(1)
        result = forecast(jsonlines(a.origins))
        # Exclusive creation preserves the sealed forecasts across evaluation retries.
        with a.forecasts.open("x") as f:
            f.writelines(json.dumps(row, allow_nan=False) + "\n" for row in result)
    else:
        summary = score(
            jsonlines(a.forecasts),
            jsonlines(a.outcomes),
            all_issues=a.all_issues,
            strict_live=a.strict_live,
        )
        a.summary.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
