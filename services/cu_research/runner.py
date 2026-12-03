"""One bounded read-only mission, resumed from the audit journal across browser processes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from services.cu_research import ReaderUnavailable
from services.cu_research.desk import Desk, Observation
from services.cu_research.fixtures import Case, build_case
from services.cu_research.journal import Episode, Journal, Mission
from services.cu_research.planner import (
    Choice,
    Memory,
    View,
    choose,
    read_circuit,
    read_meeting_point,
    supports_goal,
)
from services.cu_sandbox.ledger import Refused

MAX_DECISIONS = 12
Policy = Callable[[str, str, View, Memory], Choice]


def start(
    journal: Journal,
    layout: str,
    seed: int,
    perception: str,
    model: str | None = None,
    *,
    goal: str | None = None,
    case_factory: Callable[[str, int], Case] = build_case,
) -> Episode:
    if perception not in {"dom", "ocr"}:
        raise ValueError("Mode de perception inconnu.")
    case = case_factory(layout, seed)
    goal = case.goal if goal is None else goal
    if not supports_goal(goal, case.subject):
        raise Refused("L’objectif doit demander le point de rendez-vous du bon de cet exercice.")
    return journal.start(
        Mission(layout, seed, case.revision, goal, case.subject, case.start, perception, model)
    )


def public_view(observed: Observation, perception: str) -> View:
    view = View(observed.title, observed.text, observed.links, observed.png)
    if perception == "ocr":
        from services.cu_research.ocr import from_pixels

        return from_pixels(view)
    return view


def verify(
    case: Case, episode: Episode, seen: Observation, reread: Observation, answer: str
) -> bool:
    # The answer key is available to the verifier alone. Require a *previous* witnessed ticket,
    # its actual circuit, the matching destination sheet, and a fresh independent rendering.
    source = episode.circuit_fact
    return (
        source is not None
        and source.detail["from"] == case.subject_page
        and source.detail["circuit"] == case.circuit
        and seen.page == reread.page == case.proof_page
        and seen.fingerprint == reread.fingerprint
        and answer == case.answer
        and read_meeting_point(case.circuit, public_view(reread, "dom")) == answer
    )


def follow(
    journal: Journal,
    episode: Episode,
    desk: Desk,
    observed: Observation,
    view: View,
    link: str,
    circuit: str | None,
) -> Episode:
    found = read_circuit(episode.mission.subject, view)
    if found and (
        (circuit is not None and found != circuit)
        or read_circuit(episode.mission.subject, public_view(observed, "dom")) != found
    ):
        return journal.append(episode, "nav_review", reason="conflicting_fact")
    try:
        desk.follow(link, observed.fingerprint)
        after = desk.observe()
    except ValueError:
        return journal.append(episode, "nav_review", reason="screen_changed_or_ambiguous")
    retained = circuit or found
    visited = {(episode.mission.start, None)} | {
        (m.detail["to"], m.detail["retained_circuit"]) for m in episode.moves
    }
    detail: dict[str, Any] = {
        "from": observed.page,
        "title": view.title,
        "screen": observed.fingerprint,
        "link": link,
        "to": after.page,
        "next_screen": after.fingerprint,
        "retained_circuit": retained,
    }
    if found and not circuit:
        detail["circuit"] = found
    # A crash before this commit discards only a GET in a private browser. Checkpoint,
    # transition and new evidence all become visible together in a single audit event.
    if (after.page, retained) in visited:
        return journal.append(episode, "nav_cycle", reason="navigation_cycle", **detail)
    return journal.append(episode, "nav_follow", **detail)


def advance(journal: Journal, episode: Episode, case: Case, desk: Desk, policy: Policy) -> Episode:
    mission = episode.mission
    try:
        observed = desk.observe()
    except ValueError:
        return journal.append(episode, "nav_review", reason="unrecognized_fixture_surface")
    moves = episode.moves
    if observed.page != episode.page or (
        moves and observed.fingerprint != moves[-1].detail["next_screen"]
    ):
        return journal.append(episode, "nav_review", reason="checkpoint_changed")

    try:
        view = public_view(observed, mission.perception)
    except ReaderUnavailable:
        raise
    except Refused:
        return journal.append(
            episode, "nav_review", reason="unreadable_screen", screen=observed.fingerprint
        )
    fact = episode.circuit_fact
    circuit = str(fact.detail["circuit"]) if fact else None
    memory = Memory(circuit, tuple(str(m.detail["link"]) for m in moves))
    try:
        choice = policy(mission.goal, mission.subject, view, memory)
        if choice.kind == "stop" and mission.perception == "ocr" and policy is choose:
            from services.cu_research.ocr import retry_view

            view = retry_view(mission.goal, mission.subject, memory, view, observed.links)
            choice = policy(mission.goal, mission.subject, view, memory)
    except ReaderUnavailable:
        raise
    except Refused:
        return journal.append(
            episode, "nav_review", reason="policy_refused", screen=observed.fingerprint
        )
    if choice.kind == "answer":
        desk.open(episode.page)
        try:
            reread = desk.observe()
        except ValueError:
            return journal.append(episode, "nav_review", reason="readback_failed")
        if not verify(case, episode, observed, reread, choice.value):
            return journal.append(episode, "nav_review", reason="readback_failed")
        return journal.append(
            episode,
            "nav_verified",
            answer=choice.value,
            page=reread.page,
            screen=reread.fingerprint,
            fact_seq=fact.seq if fact else None,
        )
    if choice.kind != "follow" or view.links.count(choice.value) != 1:
        return journal.append(episode, "nav_review", reason="no_grounded_link")

    if len(moves) >= MAX_DECISIONS - 1:
        return journal.append(episode, "nav_review", reason="decision_budget")
    return follow(journal, episode, desk, observed, view, choice.value, circuit)


def run(
    journal: Journal,
    episode: Episode,
    *,
    executable_path: str | None = None,
    steps: int = MAX_DECISIONS,
    policy: Policy = choose,
    case_factory: Callable[[str, int], Case] = build_case,
) -> Episode:
    if not 0 <= steps <= MAX_DECISIONS:
        raise ValueError(f"Le nombre de décisions doit être compris entre 0 et {MAX_DECISIONS}.")
    if episode.status != "running" or steps == 0:
        return episode
    mission = episode.mission
    case = case_factory(mission.layout, mission.seed)
    if not supports_goal(mission.goal, case.subject) or (
        mission.revision,
        mission.subject,
        mission.start,
    ) != (
        case.revision,
        case.subject,
        case.start,
    ):
        raise Refused("La version du poste ou de l’objectif diffère du journal.")

    with Desk(case, executable_path) as desk:
        desk.open(episode.page)
        for _ in range(steps):
            try:
                episode = advance(journal, episode, case, desk, policy)
            except ReaderUnavailable:
                if episode.entries[-1].event != "nav_paused":
                    journal.append(episode, "nav_paused", reason="local_reader_unavailable")
                raise
            if episode.status != "running":
                break
    return episode
