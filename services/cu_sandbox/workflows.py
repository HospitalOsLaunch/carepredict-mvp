"""Versioned contracts for locally emulated workstations. There are no vendor connectors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

CLEANING = "request_cleaning_priority"
MODEL = "Qwen/Qwen3.5-27B"


@dataclass(frozen=True)
class Case:
    action: str
    title: str
    system: str
    target: str
    choice: str
    confirm: str
    before_label: str
    after_label: str
    before: dict[str, str]
    after: dict[str, str]

    def card(self) -> dict[str, str]:
        return {
            "action": self.action,
            "title": self.title,
            "system": self.system,
            "before": self.before_label,
            "after": self.after_label,
        }


def ticket(
    action: str,
    title: str,
    system: str,
    target: str,
    choice: str,
    previous: str,
    following: str,
    before_label: str,
    after_label: str,
) -> Case:
    identity = {"reference": target, "unite": "U1"}
    return Case(
        action,
        title,
        system,
        target,
        choice,
        title,
        before_label,
        after_label,
        {**identity, "statut": previous},
        {**identity, "statut": following},
    )


CASES = {
    case.action: case
    for case in (
        Case(
            "change_roster_assignment",
            "Modifier une affectation de planning",
            "Planning de garde",
            "slot-IDE07",
            "Poste IDE P07 → unité U1",
            "Modifier le planning",
            "Poste P07 en U0 · 3 IDE en U0, 2 en U1.",
            "Poste P07 réaffecté à U1 · 2 IDE en U0, 3 en U1.",
            {"poste": "P07", "unite": "U0", "ide_u0": "3", "ide_u1": "2", "minimum_u0": "2"},
            {"poste": "P07", "unite": "U1", "ide_u0": "2", "ide_u1": "3", "minimum_u0": "2"},
        ),
        Case(
            "publish_relief_mission",
            "Publier une mission de remplacement",
            "Renforts · type Hublo",
            "mission-R04",
            "Mission IDE R04 · unité U1",
            "Publier la mission",
            "Mission IDE R04 en brouillon pour un remplacement en U1.",
            "Mission R04 publiée sur le tableau fictif · aucune affectation confirmée.",
            {"mission": "R04", "role": "IDE", "unite": "U1", "statut": "brouillon"},
            {"mission": "R04", "role": "IDE", "unite": "U1", "statut": "publiée"},
        ),
        Case(
            "send_orientation_request",
            "Transmettre une demande d’orientation",
            "Orientation · type ViaTrajectoire",
            "dossier-D17",
            "Dossier D17 → SMR fictif A",
            "Transmettre la demande",
            "Dossier D17 prêt, destinataire fictif A déjà choisi.",
            "Demande D17 transmise à SMR fictif A · admission non confirmée.",
            {
                "dossier": "D17",
                "destinataire": "SMR-A",
                "statut": "prêt",
                "admission": "non confirmée",
            },
            {
                "dossier": "D17",
                "destinataire": "SMR-A",
                "statut": "transmis",
                "admission": "non confirmée",
            },
        ),
        Case(
            "reserve_bed_for_transfer",
            "Réserver un lit pour un transfert",
            "Lits et flux patients",
            "bed-U104",
            "Lit U1-04 · transfert T04",
            "Réserver le lit",
            "Lit U1-04 libre · transfert T04 en attente de lit.",
            "Lit U1-04 réservé à T04 · transfert en attente de mouvement.",
            {"lit": "U1-04", "etat_lit": "libre", "transfert": "T04", "flux": "attente de lit"},
            {
                "lit": "U1-04",
                "etat_lit": "réservé",
                "transfert": "T04",
                "flux": "attente de mouvement",
            },
        ),
        ticket(
            "dispatch_ordered_cleaning",
            "Transmettre un ordre de bionettoyage",
            "Bionettoyage",
            "job-B04",
            "Chambre fictive B04",
            "validé",
            "transmis",
            "Ordre B04 validé pour une chambre libérée.",
            "Ordre transmis ; nettoyage et disponibilité du lit non confirmés.",
        ),
        ticket(
            "open_surge_reception",
            "Ouvrir une file d’accueil supplémentaire",
            "Accueil et affluence",
            "queue-A02",
            "File d’accueil A02",
            "fermée",
            "ouverte",
            "File A02 fermée ; poste et équipe mobilisables sur autorisation.",
            "File A02 ouverte dans le poste ; aucun changement du volume des arrivées attesté.",
        ),
        ticket(
            "request_internal_transport",
            "Demander un transport interne",
            "Coordination des flux",
            "move-T07",
            "Transport interne T07",
            "validé",
            "demandé",
            "Mouvement T07 validé avec destination et transporteur disponibles.",
            "Transport demandé ; le patient n’est pas déclaré déplacé.",
        ),
        ticket(
            "register_confirmed_arrival",
            "Enregistrer une arrivée constatée",
            "Admissions et mouvements",
            "arrival-A12",
            "Mouvement d’entrée A12",
            "à saisir",
            "enregistrée",
            "Arrivée A12 constatée, saisie administrative en attente.",
            "Entrée A12 enregistrée ; aucune décision médicale d’admission.",
        ),
        ticket(
            "register_confirmed_departure",
            "Enregistrer une sortie constatée",
            "Sorties et mouvements",
            "exit-S11",
            "Mouvement de sortie S11",
            "à saisir",
            "enregistrée",
            "Sortie S11 autorisée et départ physique constaté.",
            "Sortie S11 enregistrée ; le lit n’est pas déclaré propre ou prêt.",
        ),
    )
}

TARGETS = frozenset({"priority-U0", "priority-U1", "submit", *(c.target for c in CASES.values())})


def expected_target(intent: dict[str, str]) -> str:
    if intent["action"] == CLEANING:
        return f"priority-{intent['unit']}"
    return CASES[intent["action"]].target


class Layout(TypedDict):
    title: str
    system: str
    choices: list[list[str]]
    confirm: str
    before: str
    after: str


def layout(action: str) -> Layout:
    if action == CLEANING:
        return {
            "title": "Priorité de bionettoyage",
            "system": "Bionettoyage",
            "choices": [["priority-U0", "Priorité U0"], ["priority-U1", "Priorité U1"]],
            "confirm": "Enregistrer",
            "before": "Choisir une unité.",
            "after": "Demande enregistrée et relue.",
        }
    c = CASES[action]
    return {
        "title": c.title,
        "system": c.system,
        "choices": [[c.target, c.choice]],
        "confirm": c.confirm,
        "before": c.before_label,
        "after": c.after_label,
    }
