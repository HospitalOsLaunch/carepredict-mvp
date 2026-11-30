"""Factual H4/H8 matching needs no trained model; exercise the real observation contract."""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any

from hospitalos.latent_world.observations import Truth
from scripts.latent_h4_concordance import H4Match, audit_row, match_h4

EXAMPLE = (
    Path(__file__).resolve().parents[2] / "docs/decision_support/LATENT_PILOT_READINESS_EXAMPLE"
)


def native() -> Truth:
    return Truth.model_validate(json.loads((EXAMPLE / "suivis.jsonl").read_text())["truth"])


def h8(y: Truth, **updates: Any) -> Truth:
    body = y.model_dump()
    tail = []
    for frame in body["frames"]:
        # A late queue peak that must never enter H4.
        wards = {unit: {**v, "waiting": 99} for unit, v in frame["wards"].items()}
        tail.append(
            {
                "at": frame["at"] + timedelta(hours=4),
                "available_at": frame["available_at"] + timedelta(hours=4),
                "wards": wards,
            }
        )
    return Truth.model_validate({**body, "frames": (*body["frames"], *tail), **updates})


def match(*rows: Truth, allow: bool = True) -> H4Match:
    ref = native()
    return match_h4(
        rows,
        hospital_id=ref.hospital_id,
        origin=ref.origin_at,
        units={"A", "B"},
        delayed_capture=True,
        allow_h8=allow,
    )


class ConcordanceTest(unittest.TestCase):
    def test_native_example_and_prefix_preserve_physical_and_receipt_times(self) -> None:
        y = native()
        long = h8(y)
        self.assertEqual(match(y).status, "native_h4")
        self.assertEqual(match(long, allow=False).status, "mismatch")
        selection = match(long)
        self.assertEqual(selection.status, "h8_prefix_only")
        record = audit_row("shift-1", y.hospital_id, y.origin_at, [long], selection, "synthetic")
        self.assertEqual(record["selected_source_hours"], 8)
        self.assertEqual(record["target_horizon_hours"], 4)
        self.assertEqual(record["frames"], [f.model_dump(mode="json") for f in y.frames])
        self.assertEqual(
            record["origin_observation"], y.model_dump(mode="json")["origin_observation"]
        )
        self.assertEqual(len(long.frames), 16)
        self.assertEqual(record["declared_provenance"], "synthetic")
        self.assertEqual(
            record["sources"][0]["observations_complete_not_before"],
            long.frames[-1].available_at.isoformat(),
        )
        self.assertNotIn("forecast_id", record)
        with self.assertRaises(ValueError):
            Truth.model_validate(record)  # cannot be silently re-ingested as a native/live label

    def test_agreeing_pair_selects_native_once_and_is_order_independent(self) -> None:
        y = native()
        long = h8(y, new_action_during_followup=True)  # could be in the second half
        rows = [y, long]
        selected = match(*rows)
        self.assertEqual(selected.status, "native_h4")
        self.assertIs(selected.source, y)
        self.assertEqual(
            audit_row("s", y.hospital_id, y.origin_at, rows, selected, "synthetic"),
            audit_row("s", y.hospital_id, y.origin_at, rows[::-1], match(*rows[::-1]), "synthetic"),
        )
        self.assertEqual(match(y, y).status, "duplicate_horizon")
        self.assertEqual(match().status, "missing")

    def test_source_disagreements_never_select_a_winner(self) -> None:
        y = native()
        for field in ("wards", "available_at", "origin_observation", "exposure"):
            with self.subTest(field=field):
                body = y.model_dump()
                if field == "wards":
                    body["frames"][0]["wards"]["B"]["waiting"] += 1
                elif field == "available_at":
                    body["frames"][1]["available_at"] += timedelta(seconds=1)
                elif field == "origin_observation":
                    body[field]["wards"]["B"]["occupied"] += 1
                else:
                    body["new_action_during_followup"] = True
                changed = Truth.model_validate(body)
                selected = match(changed, h8(y))
                self.assertEqual(selected.status, "conflicting_h4_h8")
                self.assertIsNone(selected.source)

    def test_never_transfer_version_identity_or_assume_timing_of_an_action(self) -> None:
        y = native()
        for binding in (
            {"forecast_id": "forecast-h8"},
            {"forecast_id": "forecast-h8", "bundle_id": "bundle-h8"},
            {"executed_plan_id": "no_op"},
        ):
            self.assertEqual(match(h8(y, **binding)).status, "h8_bound_to_forecast_or_plan")
        for exposure in (True, None):
            self.assertEqual(
                match(h8(y, new_action_during_followup=exposure)).status,
                "h8_exposure_not_proven_no_action",
            )
        self.assertEqual(
            match(h8(y, origin_observation=None)).status, "missing_decision_state_for_onset"
        )
        self.assertEqual(match(h8(y, hospital_id="other")).status, "mismatch")
        other = h8(y).model_dump()
        other["frames"][-1]["wards"].pop("B")
        self.assertEqual(match(Truth.model_validate(other)).status, "mismatch")

    def test_same_site_and_units_but_wrong_decision_is_not_a_match(self) -> None:
        body = h8(native()).model_dump()
        offset = timedelta(minutes=5)
        body["origin_at"] += offset
        for frame in (*body["frames"], body["origin_observation"]):
            frame["at"] += offset
            frame["available_at"] += offset
        self.assertEqual(match(Truth.model_validate(body)).status, "mismatch")

    def test_missing_or_mistimed_grid_is_not_repaired(self) -> None:
        y = native()
        for failure in ("gap", "duplicate_time", "early_receipt"):
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                body = h8(y).model_dump()
                if failure == "gap":
                    body["frames"] = body["frames"][:-1]
                elif failure == "duplicate_time":
                    body["frames"][1]["at"] = body["frames"][0]["at"]
                else:
                    body["frames"][-1]["available_at"] = y.origin_at
                Truth.model_validate(body)
