"""Run, resume and inspect a synthetic transport enquiry using a dedicated SQLite file."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from services.cu_research.fixtures import LAYOUTS
from services.cu_research.journal import Journal
from services.cu_research.planner import choose
from services.cu_research.runner import MAX_DECISIONS, Policy, run, start
from services.cu_sandbox.ledger import Refused


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Fichier SQLite de recherche dédié")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("start", help="Démarrer une mission fictive")
    create.add_argument("--layout", choices=LAYOUTS, default="cards")
    create.add_argument("--goal", help="Consigne de consultation pour le bon de cet exercice")
    create.add_argument("--seed", type=int, default=17)
    create.add_argument("--perception", choices=("dom", "ocr"), default="dom")
    resume = sub.add_parser("resume", help="Poursuivre la mission enregistrée")
    show = sub.add_parser("show", help="Lire le journal de la mission")
    for action in (resume, show):
        action.add_argument("id", type=UUID)
    for action in (create, resume):
        action.add_argument("--chromium", help="Chemin du binaire Chromium local")
        action.add_argument(
            "--steps",
            type=int,
            choices=range(MAX_DECISIONS + 1),
            default=MAX_DECISIONS,
            metavar="0..12",
        )
        action.add_argument("--vision-endpoint", help="Origine loopback du modèle visuel local")
        action.add_argument("--model", help="Nom du modèle déjà servi sur cette origine")
    args = parser.parse_args()
    policy: Policy = choose
    if args.command != "show" and (args.vision_endpoint or args.model):
        from services.cu_research.vision import LocalVision

        if not (args.vision_endpoint and args.model):
            parser.error("--vision-endpoint et --model sont requis ensemble.")
        policy = LocalVision(args.vision_endpoint, args.model)
    journal = Journal(args.db, existing=args.command != "start")
    episode = (
        start(journal, args.layout, args.seed, args.perception, args.model, goal=args.goal)
        if args.command == "start"
        else journal.load(args.id)
    )
    if args.command != "show":
        if args.model != episode.mission.model:
            parser.error(
                "La reprise exige la même politique et le même nom de modèle que le départ."
            )
        # Make recovery possible even if Chromium or the local inference service fails at launch.
        print(f"Épisode {episode.id}", file=sys.stderr, flush=True)
        episode = run(
            journal, episode, executable_path=args.chromium, steps=args.steps, policy=policy
        )
    result = {
        "id": str(episode.id),
        "goal": episode.mission.goal,
        "perception": episode.mission.perception,
        "policy": episode.mission.model or "local-rules",
        "status": episode.status,
        "moves": len(episode.moves),
        "circuit": episode.circuit_fact.detail["circuit"] if episode.circuit_fact else None,
        "answer": episode.entries[-1].detail.get("answer"),
        "reason": episode.entries[-1].detail.get("reason"),
    }
    if args.command == "show":
        result["journal"] = [asdict(event) for event in episode.entries]
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 2 if episode.status == "review" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Refused, ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
