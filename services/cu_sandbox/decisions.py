"""Replayable desk-mechanics comparisons. No clinical prediction or vendor traffic."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

from services.cu_sandbox.workflows import CASES

VERSION = "desk-counterfactuals/v1"
MAX_AGE = timedelta(minutes=30)
KEEP = "no_op"
ROSTER = "change_roster_assignment"
RELIEF = "publish_relief_mission"
ORIENT = "send_orientation_request"
BED = "reserve_bed_for_transfer"
# IDs describe presenting situations, never a requested winner.
SITUATIONS = {
    "shift-gap": ("Planning et renforts", "Une IDE manque en U1 ; U0 dispose d’une marge."),
    "shift-absence": ("Remplacement", "Une IDE manque en U1 ; U0 est déjà à son minimum."),
    "orientation-ready": ("Orientation", "Un dossier validé attend sa transmission au SMR choisi."),
    "transfer-wait": ("Lits et flux", "Un transfert validé attend un lit compatible."),
    "stable-shift": ("Garde couverte", "Les deux unités atteignent leur effectif cible."),
    "bed-incompatible": ("Lit incompatible", "Un transfert attend, mais le lit ne convient pas."),
    "old-handover": ("Relève périmée", "Le dernier point d’effectif date de plus de 30 minutes."),
}
LABELS = {
    "staff": ["IDE manquantes en U1", "Demande de renfort restant à publier"],
    "orientation": ["Dossiers validés restant à transmettre"],
    "beds": ["Transferts en attente d’une réservation"],
}
OPTIONS = {"staff": (ROSTER, RELIEF), "orientation": (ORIENT,), "beds": (BED,)}


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def fixture(situation: str, anchor: datetime) -> tuple[datetime, datetime, dict[str, Any]]:
    """Source snapshot from the synthetic desk, independent of how arms are ranked."""
    if situation not in SITUATIONS:
        raise ValueError("Situation inconnue.")
    domain = (
        "orientation"
        if situation == "orientation-ready"
        else "beds"
        if situation in ("transfer-wait", "bed-incompatible")
        else "staff"
    )
    objects = {act: dict(CASES[act].before) for act in OPTIONS[domain]}
    constraints: dict[str, Any]
    if domain == "staff":
        objects[ROSTER]["ide_u0"] = "2" if situation == "shift-absence" else "3"
        objects[ROSTER]["ide_u1"] = "3" if situation == "stable-shift" else "2"
        constraints = {"target_u1": 3, "eligible_ide": True, "mission_authorized": True}
    elif domain == "beds":
        constraints = {"compatible": situation != "bed-incompatible", "transfer_validated": True}
    else:
        constraints = {"staff_validated": True, "destination_confirmed": True}
    age = 65 if situation == "old-handover" else 3
    return (
        anchor - timedelta(minutes=age),
        anchor - timedelta(minutes=age - 1),
        {"domain": domain, "objects": objects, "constraints": constraints},
    )


def metrics(state: dict[str, Any]) -> list[int]:
    objects, c = state["objects"], state["constraints"]
    if state["domain"] == "staff":
        short = max(0, c["target_u1"] - int(objects[ROSTER]["ide_u1"]))
        return [short, int(short > 0 and objects[RELIEF]["statut"] != "publiée")]
    if state["domain"] == "orientation":
        return [int(objects[ORIENT]["statut"] == "prêt")]
    return [int(objects[BED]["flux"] == "attente de lit")]


def transition(state: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
    """Apply one counterfactual to a copy; predicted and actual desks remain separate."""
    after = deepcopy(state)
    obj, c = after["objects"][action], after["constraints"]
    if action == ROSTER:
        if not (c["eligible_ide"] is True and obj["poste"] == "P07" and obj["unite"] == "U0"):
            return None, "Poste non transférable."
        u0, u1 = int(obj["ide_u0"]), int(obj["ide_u1"])
        if u0 - 1 < int(obj["minimum_u0"]):
            return None, "Retirer une IDE ferait passer U0 sous son minimum."
        obj.update(unite="U1", ide_u0=str(u0 - 1), ide_u1=str(u1 + 1))
        note = "Une IDE passe de U0 à U1 ; aucun poste créé."
    elif action == RELIEF:
        if not (c["mission_authorized"] is True and obj == CASES[RELIEF].before):
            return None, "Mission non autorisée ou déjà publiée."
        obj["statut"] = "publiée"
        note = "Mission publiée ; aucune IDE supplémentaire tant qu’elle n’est pas pourvue."
    elif action == ORIENT:
        if not (
            c["staff_validated"] is True
            and c["destination_confirmed"] is True
            and obj == CASES[ORIENT].before
        ):
            return None, "Validation du dossier ou du destinataire manquante."
        obj["statut"] = "transmis"
        note = "Transmission administrative ; l’admission reste non confirmée."
    elif action == BED:
        if not (
            c["compatible"] is True and c["transfer_validated"] is True and obj == CASES[BED].before
        ):
            return None, "Lit non libre ou incompatible, ou transfert non validé."
        obj.update(etat_lit="réservé", flux="attente de mouvement")
        note = "Lit réservé ; le mouvement du patient reste à réaliser."
    else:
        raise ValueError("Action inconnue.")
    return after, note


def describe(state: dict[str, Any]) -> list[str]:
    objects, c = state["objects"], state["constraints"]
    if state["domain"] == "staff":
        r = objects[ROSTER]
        return [
            f"U0 : {r['ide_u0']} IDE, minimum {r['minimum_u0']}.",
            f"U1 : {r['ide_u1']} IDE, cible {c['target_u1']}.",
            f"Mission R04 : {objects[RELIEF]['statut']}.",
        ]
    if state["domain"] == "orientation":
        return [
            f"Dossier D17 : {objects[ORIENT]['statut']}, destinataire SMR-A.",
            "Validation du dossier et du destinataire : "
            + ("oui." if c["staff_validated"] and c["destination_confirmed"] else "non."),
        ]
    return [
        f"Lit U1-04 : {objects[BED]['etat_lit']}. Transfert T04 : {objects[BED]['flux']}.",
        "Compatibilité : " + ("oui." if c["compatible"] else "non."),
    ]


def compare(
    situation: str, episode: str, site: str, as_of: datetime, event: dict[str, Any] | None
) -> dict[str, Any]:
    """Only a unique, feasible, strictly better alternative may beat the reference."""
    evidence: dict[str, Any] = {
        "engine": VERSION,
        "episode": episode,
        "site": site,
        "situation": situation,
        "as_of": as_of.isoformat(),
        "source": event,
        "reference": KEEP,
        "facts": [],
        "metrics": [],
        "arms": [],
        "selected": None,
        "target": None,
        "reason": "Aucun état connu à la date de décision.",
        "limits": "Effets immédiats sur un poste fictif, sans effet clinique mesuré.",
    }
    if not event:
        return evidence
    state = event["state"]
    evidence["facts"] = describe(state)
    evidence["metrics"] = LABELS[state["domain"]]
    if as_of - datetime.fromisoformat(event["effective_at"]) >= MAX_AGE:
        evidence["reason"] = "État périmé : refaire le point avant de simuler."
        return evidence
    before = metrics(state)
    arms: list[dict[str, Any]] = [
        {
            "id": KEEP,
            "label": "Conserver le plan",
            "eligible": True,
            "values": before,
            "object_after": None,
            "note": "Référence : aucun changement sur le poste.",
        }
    ]
    for action in OPTIONS[state["domain"]]:
        after, note = transition(state, action)
        arms.append(
            {
                "id": action,
                "label": CASES[action].title,
                "eligible": after is not None,
                "values": metrics(after) if after is not None else None,
                "object_after": after["objects"][action] if after is not None else None,
                "note": note,
            }
        )
    evidence["arms"] = arms
    good = [a for a in arms[1:] if a["values"] is not None and a["values"] < before]
    best = [a for a in good if a["values"] == min(x["values"] for x in good)]
    if len(best) == 1:
        winner = best[0]
        evidence.update(
            selected=winner["id"], target=CASES[winner["id"]].target, reason=winner["note"]
        )
    else:
        evidence["reason"] = (
            "Plusieurs alternatives ex æquo ; décision humaine nécessaire."
            if best
            else "Aucune alternative admissible n’améliore la référence."
        )
    return evidence
