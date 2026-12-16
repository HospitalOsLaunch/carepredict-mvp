"""Episode evaluation: references, the stateless model agent, resumable runs, report, CLI."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from causaltwin.__main__ import main
from causaltwin.dynamics import EventState, EventTwinEnv, forecast_returns
from causaltwin.env import TwinEnv
from causaltwin.episodes import (
    episode_set,
    last_json_object,
    load_episodes,
    model_agent,
    render_report,
    report,
    run_episode,
    run_model,
    run_references,
    system_prompt,
)
from causaltwin.evaluate import Completion
from causaltwin.export import ExportConfig
from causaltwin.pipeline import Prepared, make_envs
from causaltwin.scm import CausalTwin


def _envs(twin: CausalTwin, prepared: Prepared, length: int = 5) -> dict[str, TwinEnv]:
    config = ExportConfig(lang="fr")
    return {e.scenario_name: e for e in make_envs(twin, prepared.panel, config, length)}


def _scripted(replies: Sequence[str], seen: list[Any] | None = None) -> Any:
    stream: Iterator[str] = iter(replies)

    def backend(messages: Sequence[Mapping[str, Any]]) -> Completion:
        if seen is not None:
            seen.append(messages)
        return Completion(next(stream, '{"price": 10}'), "end_turn", 100, 10, "scripted")

    return backend


def test_episode_set() -> None:
    eps = episode_set(["historical", "canicule"], 5, seed=3)
    assert [e.scenario for e in eps] == ["historical", "canicule"] * 2 + ["historical"]
    assert len({e.id for e in eps}) == 5 and len({e.seed for e in eps}) == 5
    assert eps == episode_set(["historical", "canicule"], 5, seed=3)
    assert eps[0].seed != episode_set(["historical", "canicule"], 5, seed=4)[0].seed


def test_last_json_object() -> None:
    assert last_json_object('a {"x": 1} b {"preview": {"promo": 1}}') == {"preview": {"promo": 1}}
    assert last_json_object('{"x": 1} then {broken') == {"x": 1}
    assert last_json_object("nothing here") is None


def test_references_and_report(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    envs = _envs(retail_twin, retail_prepared)
    assert all(isinstance(e, EventTwinEnv) for e in envs.values())
    eps = episode_set(sorted(envs), 4)
    refs = run_references(eps, envs, horizon=2, samples=2, regret_horizon=2)
    assert set(refs) == {"keep", "behaviour", "random", "forecast", "oracle"}
    # the oracle maximizes the same counterfactual returns that grade the decisions
    assert all(abs(s["regret"]) < 1e-9 for r in refs["oracle"].values() for s in r["steps"])
    assert refs == run_references(eps, envs, horizon=2, samples=2, regret_horizon=2)
    rep = report(eps, refs)
    assert rep["policies"]["keep"]["normalized"]["mean"] == pytest.approx(0.0)
    assert rep["policies"]["oracle"]["normalized"]["mean"] == pytest.approx(1.0)
    assert rep["policies"]["forecast"]["return"]["n"] == 4
    assert set(rep["by_scenario"]) == {e.scenario for e in eps}
    assert "Score normalisé" in render_report(rep)
    # forecast branches never use the realized future, and serve every action alike
    env = envs["historical"]
    state = env.reset(eps[0].seed)
    assert forecast_returns(env, state, 2, 3) == forecast_returns(env, state, 2, 3)


def test_references_without_event_layer(churn_prepared: Prepared, churn_twin: CausalTwin) -> None:
    envs = {e.scenario_name: e for e in make_envs(churn_twin, churn_prepared.panel, ExportConfig())}
    assert not any(isinstance(e, EventTwinEnv) for e in envs.values())
    eps = episode_set(sorted(envs), 2)
    refs = run_references(eps, envs, horizon=1, samples=2, regret_horizon=1)
    assert all(r["periods"] == 1 and r["events"] == {} for r in refs["keep"].values())


def test_model_agent_previews_refusals_and_fallback(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    envs = _envs(retail_twin, retail_prepared)
    ep = episode_set(["historical"], 1)[0]
    seen: list[Any] = []
    replies = [
        '{"preview": {"promo": 1}}',  # look-ahead, then asked again
        'Je lance la promotion.\n{"promo": 1, "price": 11}',
        '{"promo": 0}',  # frozen: refused with the reason
        "pas de JSON",  # refused again: the agent keeps its decisions
    ]
    agent = model_agent(_scripted(replies, seen), disclose_effects=True)
    record = run_episode(envs["historical"], ep, agent, regret_horizon=2)
    first, second = record["steps"][0], record["steps"][1]
    assert first["action"] == '{"promo": 1, "price": 11}' and first["calls"] == 2
    assert len(first["previews"]) == 1 and first["previews"][0]["previews_left"] == 2
    assert "Simulations d'anticipation de cette période" in seen[1][1]["content"]
    assert "promo → demand" in seen[0][0]["content"]  # disclosed effects
    assert second["fallback"] and len(second["refusals"]) == 2
    assert "gelé" in second["refusals"][0]
    assert "refusée : promo est gelé" in seen[3][1]["content"]
    assert second["action"] == '{"promo": 1, "price": 11}'  # kept
    assert record["events"]["preview"] == 1
    assert "Périodes récentes" in seen[2][1]["content"]
    env = envs["historical"]
    assert "promo → demand" not in system_prompt(env, env.reset(0))
    state = env.reset(ep.seed)
    assert isinstance(state, EventState)


def test_run_model_resumes_and_stops(
    retail_prepared: Prepared, retail_twin: CausalTwin, tmp_path: Path
) -> None:
    envs = _envs(retail_twin, retail_prepared, length=3)
    eps = episode_set(sorted(envs), 4)
    out = tmp_path / "episodes.jsonl"
    agent = model_agent(_scripted([]))
    counts = run_model(eps, envs, agent, out, concurrency=2, limit=2)
    assert counts["completed"] == 2 and counts["skipped"] == 2
    counts = run_model(eps, envs, agent, out, concurrency=2)
    assert counts["completed"] == 2 and counts["skipped"] == 2
    assert set(load_episodes(out)) == {e.id for e in eps}

    def broken(messages: Sequence[Mapping[str, Any]]) -> Completion:
        raise ConnectionError("no key")

    failed = tmp_path / "failed.jsonl"
    counts = run_model(eps, envs, model_agent(broken), failed, 1, max_consecutive_errors=2)
    assert counts["errors"] == 2 and counts["stopped_early"] == 1
    assert load_episodes(failed) == {}


def test_cli_episodes(retail_info: dict[str, Any], tmp_path: Path) -> None:
    work, out = tmp_path / "work", tmp_path / "ep"
    spec = str(retail_info["spec"])
    common = ["--spec", spec, "--workdir", str(work), "--demo-key", "--out", str(out)]
    small = ["--n-episodes", "3", "--length", "3", "--samples", "2", "--regret-horizon", "2"]
    main(["episodes", *common, "--model", "none", *small, "--plan-horizon", "2"])
    rep = json.loads((out / "report.json").read_text())
    assert rep["graded"] == 3 and "oracle" in rep["policies"] and "model" not in rep["policies"]
    meta = (out / "references.meta.json").read_text()
    # a model's episodes, then a report from what is on disk (references reused)
    from causaltwin.pipeline import prepare
    from causaltwin.privacy import DEMO_KEY
    from causaltwin.spec import load_spec

    prepared = prepare(load_spec(spec), DEMO_KEY, True)
    twin = CausalTwin.from_dict(prepared.spec, json.loads((work / "twin.json").read_text()))
    assert twin.identification  # restored with the twin
    envs = {e.scenario_name: e for e in make_envs(twin, prepared.panel, ExportConfig(), 3)}
    eps = episode_set(list(envs), 3)
    run_model(eps, envs, model_agent(_scripted([])), out / "episodes.jsonl")
    main(
        ["episodes", *common, "--model", "scripted", "--report-only", *small, "--plan-horizon", "2"]
    )
    rep = json.loads((out / "report.json").read_text())
    assert rep["policies"]["model"]["episodes"] == 3 and rep["model"] == "scripted"
    assert (out / "references.meta.json").read_text() == meta
    with pytest.raises(SystemExit):
        main(["episodes", *common, "--model", "x", "--dry-run", *small])
    main(["episodes", *common, "--model", "x", "--dry-run", "--price-in", "4", "--price-out", "20"])
