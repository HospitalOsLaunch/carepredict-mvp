"""Translate an archived H4 no-action forecast and a dated synthetic handover into desk options."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from services.cu_sandbox.decisions import MAX_AGE, digest
from services.cu_sandbox.workflows import CASES

VERSION = "h4-operational-levers/v1"
THRESHOLD = 0.5  # sandbox policy, not a clinically qualified alert threshold
RESOURCES = {
    "waiting": "File d’attente",
    "beds": "Occupation des lits",
    "nursing_backlog": "Charge soignante en attente",
}
TARGET = {"waiting": "waiting", "beds": "occupied", "nursing_backlog": "nursing_backlog_minutes"}
RESOURCE_UNIT = {"waiting": "patients", "beds": "lits occupés", "nursing_backlog": "min de soins"}
LABELS = {
    "roster_authorized": "réaffectation autorisée",
    "relief_authorized": "mission autorisée",
    "room_released": "chambre libérée",
    "cleaning_order_validated": "ordre de nettoyage validé",
    "orientation_validated": "dossier d’orientation validé",
    "destination_confirmed": "destination confirmée",
    "reception_staff_ready": "équipe et poste disponibles",
    "reception_authorized": "ouverture autorisée",
    "transfer_validated": "mouvement validé",
    "bed_free_compatible": "lit libre compatible",
    "transport_available": "transport disponible",
    "arrival_witnessed": "arrivée constatée",
    "arrival_to_record": "entrée restant à saisir",
    "discharge_authorized": "sortie autorisée",
    "departure_witnessed": "départ physique constaté",
    "departure_to_record": "sortie restant à saisir",
}


class Facts(BaseModel):
    """Only U0/U1 fixture facts. Missing observations never make an action eligible."""

    model_config = ConfigDict(extra="forbid", strict=True)
    ide_u0: int | None = Field(default=None, ge=0, le=20)
    ide_u1: int | None = Field(default=None, ge=0, le=20)
    roster_authorized: bool = False
    relief_authorized: bool = False
    room_released: bool = False
    cleaning_order_validated: bool = False
    orientation_validated: bool = False
    destination_confirmed: bool = False
    reception_staff_ready: bool = False
    reception_authorized: bool = False
    transfer_validated: bool = False
    bed_free_compatible: bool = False
    transport_available: bool = False
    arrival_witnessed: bool = False
    arrival_to_record: bool = False
    discharge_authorized: bool = False
    departure_witnessed: bool = False
    departure_to_record: bool = False


# Reproducible site policy, not learned treatment effects. Every predicate is conjunctive.
RULES = {
    "change_roster_assignment": ("nursing_backlog", ("roster_authorized",)),
    "publish_relief_mission": ("nursing_backlog", ("relief_authorized",)),
    "dispatch_ordered_cleaning": ("beds", ("room_released", "cleaning_order_validated")),
    "send_orientation_request": ("beds", ("orientation_validated", "destination_confirmed")),
    "open_surge_reception": ("waiting", ("reception_staff_ready", "reception_authorized")),
    "reserve_bed_for_transfer": ("beds", ("transfer_validated", "bed_free_compatible")),
    "request_internal_transport": (
        "waiting",
        ("transfer_validated", "destination_confirmed", "transport_available"),
    ),
    "register_confirmed_arrival": ("waiting", ("arrival_witnessed", "arrival_to_record")),
    "register_confirmed_departure": (
        "beds",
        ("discharge_authorized", "departure_witnessed", "departure_to_record"),
    ),
}


def stamp(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("Horodatage source manquant.")
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("Horodatage source sans fuseau.")
    return value.astimezone(UTC)


def numeric(value: object, *, probability: bool = False) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("Mesure H4 invalide.")
    n = float(value)
    if not math.isfinite(n) or n < 0 or (probability and n > 1):
        raise ValueError("Mesure H4 hors limites.")
    return n


def freeze(facts: Facts) -> dict[str, Any]:
    objects = {act: dict(CASES[act].before) for act in RULES}
    roster = objects["change_roster_assignment"]
    roster.update(ide_u0=str(facts.ide_u0), ide_u1=str(facts.ide_u1))
    return {"unit": "U1", "constraints": facts.model_dump(), "objects": objects}


def forecast(a: dict[str, Any], site: str, now: datetime) -> dict[str, Any]:
    """Only future marginals under no_op. Never sum marginal risks into an 'any-time' risk."""
    try:
        cutoff, issued, delivered = (
            stamp(a[k]) for k in ("knowledge_at", "issued_at", "delivered_at")
        )
        if not (
            a["hospital_id"] == site
            and site.startswith("cu-demo-")
            and a["mode"] == "live"
            and a["horizon_hours"] == 4
            and a["step_minutes"] == 30
            and a["flow_readout"] in {"legacy_work_only", "work_only"}
            and stamp(a["observed_at"]) <= stamp(a["observations_available_at"]) <= cutoff
            and stamp(a["graph_available_at"]) <= cutoff == stamp(a["decision_at"])
            and cutoff <= issued <= delivered <= now
            and now - cutoff < MAX_AGE
            and all(
                isinstance(a[k], str) and a[k] for k in ("forecast_id", "bundle_id", "input_sha256")
            )
        ):
            raise ValueError("Source H4 incompatible, périmée ou pas encore disponible.")
        times = [stamp(t) for t in a["target_times"]]
        if times != [cutoff + timedelta(minutes=30 * i) for i in range(1, 9)]:
            raise ValueError("Grille H4 incohérente.")
        units, resources, targets = a["unit_ids"], a["risk_resources"], a["targets"]
        if (
            len(units) != 2
            or set(units) != {"U0", "U1"}
            or len(resources) != 3
            or set(resources) != set(RESOURCES)
            or len(targets) != len(set(targets))
            or not {*TARGET.values(), "arrivals"} <= set(targets)
        ):
            raise ValueError("Unités, ressources ou mesures H4 incompatibles.")
        (ref,) = (arm for arm in a["plans"] if arm["id"] == "no_op")
        risk, mean, limits = ref["risks"], ref["mean"], a["limits"]
        if (
            ref["executable_at_issue"] is not True
            or len(risk) != 8
            or len(mean) != 8
            or len(limits) != 2
            or any(len(row) != 3 for row in limits)
            or any(len(step) != 2 or any(len(row) != 3 for row in step) for step in risk)
            or any(len(step) != 2 or any(len(row) != len(targets) for row in step) for step in mean)
        ):
            raise ValueError("Prévision de référence incomplète.")
        peaks: dict[str, dict[str, Any]] = {}
        donor = 0.0
        for u, unit in enumerate(units):
            for r, resource in enumerate(resources):
                threshold = numeric(limits[u][r])
                ps = [numeric(step[u][r], probability=True) for step in risk]
                i = max((i for i, t in enumerate(times) if t > now), key=lambda i: ps[i])
                if unit == "U1":
                    peaks[resource] = {
                        "p": ps[i],
                        "at": times[i].isoformat(),
                        "limit": threshold,
                        "mean": numeric(mean[i][u][targets.index(TARGET[resource])]),
                        "label": RESOURCES[resource],
                        "unit": RESOURCE_UNIT[resource],
                    }
                elif resource == "nursing_backlog":
                    donor = ps[i]
        uid = units.index("U1")
        arrivals = sum(numeric(step[uid][targets.index("arrivals")]) for step in mean)
        return {
            "id": a["forecast_id"],
            "bundle": a["bundle_id"],
            "input_sha256": a["input_sha256"],
            "archive_sha256": digest(a),
            "readout": a["flow_readout"],
            "knowledge_at": cutoff.isoformat(),
            "issued_at": issued.isoformat(),
            "unit": "U1",
            "peaks": peaks,
            "donor_nursing_peak": donor,
            "expected_arrivals_h4": arrivals,
            "threshold": THRESHOLD,
        }
    except (KeyError, TypeError, IndexError, ValueError, OverflowError) as exc:
        raise ValueError("Archive H4 inutilisable ; aucun ordre créé.") from exc


def compare(
    a: dict[str, Any], site: str, episode: str, now: datetime, event: dict[str, Any] | None
) -> dict[str, Any]:
    f = forecast(a, site, now)
    if (
        not event
        or not stamp(event["effective_at"])
        <= stamp(event["recorded_at"])
        <= stamp(f["knowledge_at"])
        or now - stamp(event["effective_at"]) >= MAX_AGE
    ):
        raise ValueError("Relève absente, périmée ou connue après la prévision.")
    c = Facts.model_validate(event["state"]["constraints"])
    if event["state"] != freeze(c):
        raise ValueError("La relève ne correspond pas au contrat métier.")
    arms: list[dict[str, Any]] = [
        {
            "id": "no_op",
            "label": "Conserver le plan",
            "eligible": True,
            "values": [0],
            "object_after": None,
            "note": "Référence H4 ; aucune écriture.",
        }
    ]
    eligible: dict[str, float] = {}
    for action, (resource, flags) in RULES.items():
        case = CASES[action]
        p = f["peaks"][resource]["p"]
        why = []
        if p < THRESHOLD:
            why.append("Seuil de vigilance non atteint pour cette tension.")
        missing = [LABELS[flag] for flag in flags if getattr(c, flag) is not True]
        if missing:
            why.append("À confirmer : " + ", ".join(missing) + ".")
        if action in ("change_roster_assignment", "publish_relief_mission") and c.ide_u1 != 2:
            why.append("Le poste fictif ne confirme pas le déficit d’une IDE en U1 (cible : 3).")
        if action == "change_roster_assignment" and (
            c.ide_u0 != 3 or f["donor_nursing_peak"] >= THRESHOLD
        ):
            why.append("Marge ou absence de tension non confirmée pour l’unité donneuse U0.")
        if not why:
            eligible[action] = p
        arms.append(
            {
                "id": action,
                "label": case.title,
                "eligible": not why,
                "values": None if why else [1],
                "object_after": None if why else dict(case.after),
                "resource": resource,
                "note": " ".join(why) if why else case.after_label,
            }
        )
    # A verified available internal slot covers the gap; a job posting does not.
    ranked = dict(eligible)
    if "change_roster_assignment" in ranked:
        ranked.pop("publish_relief_mission", None)
    best = [action for action in ranked if ranked[action] == max(ranked.values())]
    win = best[0] if len(best) == 1 else None
    return {
        "engine": VERSION,
        "episode": episode,
        "site": site,
        "situation": "point-multimetier-h4",
        "as_of": now.isoformat(),
        "reference": "no_op",
        "forecast": f,
        "source": event,
        "facts": [
            f"Unité U1 ; arrivées attendues sur les 4 h : {f['expected_arrivals_h4']:.1f}.",
            "Effectif constaté U0 / U1 : "
            + " / ".join(str(n) if n is not None else "inconnu" for n in (c.ide_u0, c.ide_u1))
            + ".",
        ],
        "metrics": ["Étapes métier réalisées sur le poste fictif"],
        "arms": arms,
        "selected": win,
        "target": CASES[win].target if win else None,
        "reason": (
            f"{RESOURCES[RULES[win][0]]} : pic de risque sans action {eligible[win]:.0%}. "
            "Préconditions confirmées. " + CASES[win].after_label
            if win
            else "Plusieurs actions de même priorité : revue humaine, aucun ordre."
            if best
            else "Pas de levier admissible associé à une tension prévue."
        ),
        "limits": "Pics de risque par demi-heure sans action, non cumulés. "
        "La règle compare des opérations, pas leur efficacité clinique. Le risque lits "
        "peut être sous-estimé ; aucune validation pilote.",
    }
