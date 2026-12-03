"""Persistent objectives, atomic checkpoints and independent outcome checks."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from services.cu_research import ReaderUnavailable
from services.cu_research.desk import Observation
from services.cu_research.fixtures import build_case
from services.cu_research.journal import Episode, Journal, StaleRevision
from services.cu_research.planner import Choice, Memory, View, choose
from services.cu_research.runner import run, start, verify
from services.cu_sandbox.ledger import Ledger, Refused, digest

requires_browser = pytest.mark.skipif(
    os.environ.get("HOSPITALOS_CU_BROWSER_TEST") != "1", reason="requires Playwright and Chromium"
)
BINARY = os.environ.get("CU_TEST_CHROMIUM")


def test_research_rejects_an_existing_operational_database_without_modifying_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "operational.db"
    _ = Ledger(path, lambda: datetime.now(UTC))
    before = path.read_bytes()
    with pytest.raises(Refused, match="dédié"):
        Journal(path)
    assert path.read_bytes() == before


def test_show_reads_a_readonly_file_while_another_writer_holds_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "archived #1.db"
    episode = start(Journal(path), "cards", 0, "dom")
    original = path.read_bytes()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        path.chmod(0o444)
        try:
            output = subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "services.cu_research",
                    "--db",
                    str(path),
                    "show",
                    str(episode.id),
                ],
                text=True,
                timeout=15,
            )
        finally:
            path.chmod(0o600)
    assert json.loads(output)["goal"] == episode.mission.goal
    assert path.read_bytes() == original


@pytest.mark.parametrize("foreign_history", [False, True])
def test_legacy_research_db_resumes_but_refuses_any_operational_data(
    tmp_path: Path, foreign_history: bool
) -> None:
    path = tmp_path / "v1.db"
    original = start(Journal(path), "cards", 0, "dom")
    # Recreate the first prototype's valid on-disk layout: nav_format plus a full empty desk schema.
    old = Ledger(path, lambda: datetime.now(UTC) - timedelta(days=10))
    reopened = Journal(path, existing=True)
    assert reopened.load(original.id) == original
    paused = reopened.append(original, "nav_paused", reason="local_reader_unavailable")
    assert reopened.load(original.id) == paused
    if foreign_history:
        with old.tx() as db:
            old.event(db, "desk-example", "order_proposed")
    else:
        # A desk opened on the same legacy file. Merely inspecting it must never purge its readers.
        old.exercise(uuid4(), viewer="v" * 64, operator="s" * 64)
    before = path.read_bytes()
    with pytest.raises(Refused, match="opérationnel"):
        Journal(path, existing=True)
    with pytest.raises(Refused, match="opérationnel"):
        Journal(path)
    with pytest.raises(Refused, match="opérationnel"):
        reopened.load(original.id)
    with pytest.raises(Refused, match="opérationnel"):
        reopened.append(paused, "nav_review", reason="test")
    assert path.read_bytes() == before


def test_a_concurrent_advance_cannot_replace_the_winning_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "research.db"
    journal = Journal(path)
    episode = start(journal, "cards", 0, "dom")
    ready = Barrier(2)

    def advance(worker: str) -> Episode | None:
        peer = Journal(path, existing=True)
        same = peer.load(episode.id)
        ready.wait(timeout=10)
        try:
            return peer.append(same, "nav_follow", to=worker, **{"from": same.page})
        except StaleRevision:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(advance, ("page-a", "page-b")))
    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert journal.load(episode.id) == winners[0]
    assert len(winners[0].moves) == 1


def test_revision_and_goal_are_bound_before_opening_browser(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "memory.db")
    episode = start(
        journal, "cards", 17, "dom", goal="Quel est le lieu de rendez-vous du bon T39 ?"
    )
    with pytest.raises(Refused, match="objectif"):
        start(journal, "cards", 17, "dom", goal="Modifier le bon T39.")
    case = build_case("cards", 17)
    with pytest.raises(Refused, match="version"):
        run(journal, episode, case_factory=lambda *_: replace(case, answer="Autre valeur"))
    assert journal.load(episode.id).entries == episode.entries


def test_readback_requires_provenance_match_and_single_visible_field(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "memory.db")
    episode = start(journal, "cards", 17, "dom")
    case = build_case("cards", 17)
    seen = Observation(
        case.proof_page,
        f"Circuit {case.circuit}",
        "Lieu de rendez-vous : " + case.answer,
        (),
        digest("screen"),
        b"",
    )
    assert not verify(case, episode, seen, seen, case.answer)  # lucky guess
    episode = journal.append(
        episode, "nav_follow", circuit=case.circuit, to=seen.page, **{"from": case.subject_page}
    )
    assert verify(case, episode, seen, seen, case.answer)
    assert not verify(case, episode, seen, seen, case.answer + " !")
    assert not verify(case, episode, seen, replace(seen, fingerprint=digest("stale")), case.answer)
    for title in ("Circuit", "Circuit C999", f"Circuit {case.circuit} et C999"):
        contradictory = replace(seen, title=title)
        assert not verify(case, episode, contradictory, contradictory, case.answer)
    mixed = replace(seen, text=seen.text + "\nAutre circuit C999")
    assert not verify(case, episode, mixed, mixed, case.answer)
    for extra in ("", "Autre destination", case.answer):
        duplicate = replace(seen, text=seen.text + "\nPoint de rendez-vous : " + extra)
        assert not verify(case, episode, duplicate, duplicate, case.answer)


@requires_browser
def test_cli_resumes_in_a_new_process_after_the_fact_leaves_the_screen(tmp_path: Path) -> None:
    db = tmp_path / "nav.sqlite"
    cmd = [sys.executable, "-m", "services.cu_research", "--db", str(db)]
    chromium = ["--chromium", BINARY] if BINARY else []

    def cli(*args: str) -> dict[str, Any]:
        result = json.loads(subprocess.check_output([*cmd, *args], text=True, timeout=60))
        assert isinstance(result, dict)
        return result

    paused = cli("start", "--layout", "cards", "--seed", "2027", "--steps", "3", *chromium)
    assert (paused["status"], paused["moves"], paused["circuit"]) == ("running", 3, "C84")
    done = cli("resume", paused["id"], *chromium)
    assert (done["status"], done["moves"], done["answer"]) == ("verified", 5, "Galerie verte")
    trace = cli("show", done["id"])["journal"]
    assert trace[0]["detail"]["goal"] == done["goal"] == paused["goal"]
    assert trace[-1]["detail"]["fact_seq"] == trace[3]["seq"]
    assert cli("resume", done["id"], "--chromium", "/nonexistent") == done
    assert cli("show", done["id"])["journal"] == trace
    with closing(sqlite3.connect(db)) as conn:
        assert {
            r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        } == {"audit", "nav_format"}


@requires_browser
@pytest.mark.parametrize("layout", ["table", "cards"])
def test_objective_requires_retaining_the_offscreen_circuit(tmp_path: Path, layout: str) -> None:
    journal = Journal(tmp_path / "nav.db")

    def forget(goal: str, subject: str, view: View, memory: Memory) -> Choice:
        return choose(goal, subject, view, Memory(None, ()))

    assert (
        run(journal, start(journal, layout, 2, "dom"), executable_path=BINARY).status == "verified"
    )
    deprived = run(journal, start(journal, layout, 2, "dom"), policy=forget, executable_path=BINARY)
    assert deprived.status == "review"
    assert deprived.entries[-1].detail["reason"] in {"no_grounded_link", "navigation_cycle"}


@requires_browser
def test_interrupted_get_resumes_only_from_the_committed_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "nav.db"
    journal = Journal(path)
    episode = start(journal, "table", 17, "dom")
    with (
        patch.object(journal, "append", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        run(journal, episode, executable_path=BINARY)
    peer = Journal(path, existing=True)
    assert peer.load(episode.id) == episode
    result = run(peer, peer.load(episode.id), executable_path=BINARY)
    assert result.status == "verified"
    assert len(result.moves) == 4


@requires_browser
def test_temporary_outage_resumes_but_invalid_decision_ends_in_review(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "nav.db")
    episode = start(journal, "cards", 73, "dom")

    def unavailable(*_: object) -> Choice:
        raise ReaderUnavailable("local outage")

    def invalid(*_: object) -> Choice:
        raise Refused("untrusted model payload")

    with pytest.raises(ReaderUnavailable):
        run(journal, episode, executable_path=BINARY, policy=unavailable)
    paused = journal.load(episode.id)
    assert paused.status == "running" and paused.entries[-1].event == "nav_paused"
    result = run(journal, paused, executable_path=BINARY, policy=invalid)
    assert result.status == "review" and result.entries[-1].detail["reason"] == "policy_refused"
    assert "untrusted model payload" not in repr(result)
    assert run(journal, result, executable_path="/nonexistent") == result
