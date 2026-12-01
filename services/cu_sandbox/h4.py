"""Pure checks on archived H4 evidence. Replaying a decision never advances its clock."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from services.cu_sandbox import reference
from services.cu_sandbox.decisions import MAX_AGE, digest
from services.cu_sandbox.workflows import CLEANING, MODEL, expected_target

VERSION = "archived-latent-h4/v2"


def stamp(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("Horodatage source manquant.")
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("Horodatage source sans fuseau.")
    return value.astimezone(UTC)


def census_deadline(a: dict[str, Any], site: str, as_of: datetime) -> datetime:
    """Receiving or issuing a new forecast does not refresh its physical observation."""
    obs, available, cutoff, issued, delivered = (
        stamp(a[k])
        for k in (
            "observed_at",
            "observations_available_at",
            "knowledge_at",
            "issued_at",
            "delivered_at",
        )
    )
    if not (
        site.startswith("cu-demo-")
        and a["hospital_id"] == site
        and a["mode"] == "live"
        and a["horizon_hours"] == 4
        and a["flow_readout"] in {"legacy_work_only", "work_only"}
        and obs <= available <= cutoff == stamp(a["decision_at"])
        and stamp(a["graph_available_at"]) <= cutoff <= issued <= delivered <= as_of < obs + MAX_AGE
    ):
        raise ValueError("Archive H4 future, périmée ou incompatible.")
    return obs + MAX_AGE


def command(archive: dict[str, Any], site: str) -> dict[str, str] | None:
    """Derive the action only from the immutable server archive, never from Qwen."""
    plan = archive.get("shift_plan") or {}
    arm: dict[str, Any] = next(
        (row for row in archive.get("plans", ()) if row.get("id") == "shift-change"),
        {},
    )
    priority = arm.get("cleaning_priority") or {}
    unit = plan.get("alternative_unit_id")
    live_record = plan.get("live_record") or {}
    if not (
        archive.get("hospital_id") == site
        and site.startswith("cu-demo-")
        and all(
            isinstance(archive.get(field), str) and archive.get(field)
            for field in ("forecast_id", "bundle_id", "input_sha256")
        )
        and archive.get("mode") == "live"
        and archive.get("recommendation_status") == "ready"
        and archive.get("selected_plan") == "shift-change"
        and plan.get("status") == "change_supported"
        and live_record.get("id")
        and plan.get("nominal", {}).get("supports_change") is True
        and arm.get("available_to_recommend") is True
        and arm.get("executable_at_issue") is True
        and {plan.get("planned_unit_id"), unit} == {"U0", "U1"}
        and priority.get("unit_id") == unit
        and stamp(archive["issued_at"]) < stamp(plan["start_at"]) < stamp(plan["end_at"])
    ):
        return None
    deadline = min(
        census_deadline(archive, site, stamp(archive["delivered_at"])), stamp(plan["start_at"])
    )
    return {
        "write_before": deadline.isoformat(),
        "episode": str(archive["forecast_id"]),
        "bundle": str(archive["bundle_id"]),
        "input": str(archive["input_sha256"]),
        "window": str(live_record["id"]),
        "issued_at": str(archive["issued_at"]),
        "site": site,
        "action": CLEANING,
        "from_unit": str(plan["planned_unit_id"]),
        "unit": str(unit),
        "start": str(plan["start_at"]),
        "end": str(plan["end_at"]),
        "model": MODEL,
    }


def h4_comparison(
    archive: dict[str, Any], site: str
) -> tuple[dict[str, Any], dict[str, str] | None]:
    """Keep archived paired estimates and unit guardrails, not a reconstruction by the LLM."""
    plan = archive.get("shift_plan") or {}
    nominal = plan.get("nominal") or {}
    arms = archive.get("plans") or []
    ref = [a for a in arms if a.get("id") == "no_op"]
    alt = [a for a in arms if a.get("id") == "shift-change"]
    check = (alt[0].get("verification") or {}) if len(alt) == 1 else {}
    raw = [nominal.get("gain_patient_minutes"), nominal.get("gain_lower_95")]
    nums = [float(x) for x in raw if isinstance(x, (float, int)) and not isinstance(x, bool)]
    finite = len(nums) == 2 and all(math.isfinite(x) for x in nums)
    samples = check.get("samples")
    units = nominal.get("unit_wait_effects") or {}
    issued = archive.get("issued_at")
    as_of = archive.get("knowledge_at")
    ok = False
    try:
        intent = command(archive, site)
        if intent and finite and isinstance(as_of, str) and isinstance(issued, str):
            ok = bool(
                archive["horizon_hours"] == 4
                and len(ref) == 1
                and ref[0].get("executable_at_issue") is True
                and len(alt) == 1
                and alt[0].get("requires_unit_review") is False
                and alt[0].get("benefit_unconfirmed") is False
                and set(units) == {intent["unit"], intent["from_unit"]}
                and all(v.get("requires_review") is False for v in units.values())
                and type(samples) is int
                and samples >= 8
                and samples == plan.get("samples")
                and nums == [check.get("gain_vs_no_op"), check.get("gain_lower_95")]
                and 0 < nums[1] <= nums[0]
                and stamp(archive["observations_available_at"]) <= stamp(as_of) <= stamp(issued)
                and stamp(plan["recorded_at"]) <= stamp(as_of)
                and stamp(as_of) + timedelta(minutes=alt[0]["cleaning_priority"]["start_min"])
                == stamp(intent["start"])
                and stamp(as_of) + timedelta(minutes=alt[0]["cleaning_priority"]["end_min"])
                == stamp(intent["end"])
            )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        intent = None
    if not ok:
        intent = None
    evidence = {
        "engine": VERSION,
        "episode": archive.get("forecast_id"),
        "site": site,
        "situation": "shift-plan-h4",
        "as_of": as_of,
        "reference": "no_op",
        "source": reference.sealed(
            {
                "archive_sha256": digest(archive),
                "input_sha256": archive.get("input_sha256"),
                "bundle": archive.get("bundle_id"),
                "issued_at": issued,
                "verification_samples": samples,
                "unit_wait_effects": units,
            },
            archive,
        ),
        "facts": [
            f"Plan consigné : {plan.get('planned_unit_id') or 'non renseigné'}.",
            f"Unité alternative : {plan.get('alternative_unit_id') or 'non renseignée'}.",
        ],
        "metrics": ["Gain d’attente (min-patients)", "Borne inférieure à 95 % (min-patients)"],
        "arms": [
            {
                "id": a["id"],
                "label": "Conserver le plan"
                if a["id"] == "no_op"
                else "Changer la priorité de bionettoyage",
                "eligible": a.get("available_to_recommend") is True,
                "values": [0, 0] if a["id"] == "no_op" else nums if finite else None,
                "note": "Référence appariée."
                if a["id"] == "no_op"
                else f"Vérification indépendante : {samples or 0} tirages.",
            }
            for a in [*ref, *alt]
        ],
        "selected": "shift-change" if intent else None,
        "target": expected_target(intent) if intent else None,
        "reason": "Gain vérifié dans la simulation ; les limites par unité sont respectées."
        if intent
        else "Le plan conservé, les garde-fous ou les preuves H4 ne permettent pas d’agir.",
        "limits": "Gain H4 simulé et archivé, non observé à l’hôpital.",
    }
    return evidence, intent
