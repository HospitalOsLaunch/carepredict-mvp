"""Several agents on one twin: partial views, own roles and objectives, arbitration of a
shared lever, messages, exact regrets, references, model agents, server, export."""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.demo import retail_team
from causaltwin.episodes import episode_set
from causaltwin.evaluate import Completion
from causaltwin.multiagent import (
    REFERENCES,
    MultiAgentEnv,
    MultiState,
    Turn,
    chat_episodes,
    model_agent,
    reference_policy,
    render_report,
    report,
    run_multi_episode,
    run_references,
)
from causaltwin.pipeline import Prepared, prepare
from causaltwin.privacy import DEMO_KEY, mask_spec
from causaltwin.protocol import counterfactual_returns
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService
from causaltwin.spec import AgentSpec, MultiAgent, SpecError, load_spec, spec_from_dict
from causaltwin.systems import SystemsEnv, SystemsState


@pytest.fixture(scope="module")
def team_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail_team(tmp_path_factory.mktemp("retail_team"), seed=0)


@pytest.fixture(scope="module")
def team_prepared(team_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(team_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="module")
def team_twin(team_prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(team_prepared.spec, team_prepared.panel, team_prepared.experiments)


def _menv(
    twin: CausalTwin,
    prepared: Prepared,
    multiagent: MultiAgent | None = None,
    horizon: int = 8,
    **kw: Any,
) -> MultiAgentEnv:
    if multiagent is not None:
        twin = copy.copy(twin)
        twin.spec = replace(twin.spec, multiagent=multiagent)
    kw.setdefault("mode", "augmented")
    kw.setdefault("noise", "gaussian")
    return MultiAgentEnv(SystemsEnv(twin, prepared.panel, horizon=horizon, **kw))


def _shared_price(twin: CausalTwin) -> MultiAgent:
    """The demo's agents, the purchasing agent also deciding the price (no role limits)."""
    m = twin.spec.multiagent
    buyer = replace(m.agents[1], levers=("commande", "price"), role="")
    return replace(m, agents=(m.agents[0], buyer))


def _sys(state: MultiState) -> SystemsState:
    assert isinstance(state.inner, SystemsState)
    return state.inner


# -- spec ----------------------------------------------------------------------------------------
def test_spec_round_trip_and_validation(team_info: dict[str, Any]) -> None:
    path = Path(team_info["spec"])
    spec = load_spec(path)
    m = spec.multiagent
    assert [a.name for a in m.agents] == ["commercial", "approvisionnement"]
    assert m.agents[1].objective.ledger[0] == ("orders", -1.0)
    again = spec_from_dict(spec.to_dict(), str(path.parent))
    assert again.multiagent == m
    plain = replace(spec, multiagent=MultiAgent())
    assert "multiagent" not in plain.to_dict()

    def problems(edit: Any) -> str:
        data: dict[str, Any] = json.loads(path.read_text())
        edit(data)
        with pytest.raises(SpecError) as info:
            spec_from_dict(data, str(path.parent))
        return str(info.value)

    def agents(d: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = d["multiagent"]["agents"]
        return out

    assert "not a lever" in problems(lambda d: agents(d)[0]["levers"].append("demand"))
    assert "unknown role" in problems(lambda d: agents(d)[0].update(role="chef"))
    assert "governance.role" in problems(lambda d: d["governance"].update(role="commercial"))
    assert "unique" in problems(lambda d: agents(d)[1].update(name="commercial"))
    assert "reserved" in problems(lambda d: agents(d)[1].update(name="all"))
    assert "cannot observe" in problems(lambda d: agents(d)[1]["observe"].append("meteo"))
    assert "ledger line" in problems(lambda d: agents(d)[1]["objective"]["ledger"].update(x=1))
    assert "actor" in problems(lambda d: agents(d)[1].update(name="controle_gestion"))


def test_privacy_masks_agent_terms_and_renames_agents(team_info: dict[str, Any]) -> None:
    path = Path(team_info["spec"])
    data: dict[str, Any] = json.loads(path.read_text())
    data["multiagent"]["agents"][0]["objective"]["terms"] = [
        {"variables": ["price", "demand"], "weight": 1.0}
    ]
    spec = spec_from_dict(data, str(path.parent))
    masked, _ = mask_spec(spec, {"demand": 2.0, "price": 0.5})
    term = masked.multiagent.agents[0].objective.terms[0]
    assert term.weight == pytest.approx(1.0)  # the reward keeps its unit: 1 / (2 x 0.5)
    assert (
        masked.multiagent.agents[1].objective.ledger == spec.multiagent.agents[1].objective.ledger
    )
    data["privacy"]["aliases"] = {"commercial": "agent_a", "promo": "lever_p"}
    data["multiagent"]["agents"][0]["description"] = "commercial : prix et promotions"
    prepared = prepare(spec_from_dict(data, str(path.parent)), DEMO_KEY, True)
    m = prepared.spec.multiagent
    assert m.agents[0].name == "agent_a" and m.agents[0].description.startswith("agent_a")
    assert m.agents[0].levers == ("price", "lever_p")
    assert "stock" in m.agents[1].observe


# -- views ---------------------------------------------------------------------------------------
def test_views_hide_what_an_agent_does_not_observe(
    team_prepared: Prepared, team_twin: CausalTwin
) -> None:
    menv = _menv(team_twin, team_prepared, lang="fr")
    state = menv.reset(3)
    buyer = menv.render(state, "approvisionnement").split("\n", 1)[1]  # after the domain line
    for hidden in ("price", "promo", "temperature", "erp", "crm", "direction_regionale"):
        assert hidden not in buyer
    assert "stock (" in buyer and "commande: 0, 50, 100, 150" in buyer
    seller = menv.observe(state, "commercial")
    assert "stock" not in seller["systems"] and set(seller["systems"]) == {"erp", "crm"}
    assert "temperature" in seller and "price[t-1]" in seller
    assert "previews_left" not in seller  # no look-ahead in this mode
    # a change of price is announced to the agent who sees the price only
    menv.step(state, {"commercial": {"price": 11}})  # applied at the start of the next period
    assert any("price" in m for m in state.inner.inbox)
    assert not any("price" in m for m in menv.observe(state, "approvisionnement")["events"])
    assert any("price" in m for m in menv.observe(state, "commercial")["events"])
    # a stock-out concerns the stock and the promotions it freezes: both agents hear of it
    _sys(state).stock["stock"] = 0.0
    menv.step(state, {})
    assert any("rupture" in m for m in menv.observe(state, "approvisionnement")["events"])
    assert any("rupture" in m for m in menv.observe(state, "commercial")["events"])


def test_each_agent_acts_within_its_own_role(
    team_prepared: Prepared, team_twin: CausalTwin
) -> None:
    menv = _menv(team_twin, team_prepared, lang="fr")
    state = menv.reset(3)
    assert menv.options(state, "commercial") == {"price": (9.0, 10.0, 11.0), "promo": (0.0, 1.0)}
    assert menv.options(state, "approvisionnement") == {"commande": (0.0, 50.0, 100.0, 150.0)}
    assert "ne décide pas price" in menv.check(state, "approvisionnement", {"price": 11})
    assert "hors des limites du rôle commercial" in menv.check(state, "commercial", {"price": 12})
    assert "n'a pas de place" in menv.check(state, "commercial", {"price": 10.5})
    with pytest.raises(ValueError, match="approvisionnement: approvisionnement ne décide pas"):
        menv.step(state, {"approvisionnement": {"price": 11}})
    menv.step(state, {"commercial": {"price": 11}})
    assert menv.options(state, "commercial")["price"] == (10.0, 11.0)  # at most 1 € per decision
    assert menv.joint_actions(state) == sorted(set(menv.joint_actions(state)))


# -- arbitration, rewards, messages ---------------------------------------------------------------
def test_the_first_listed_agent_wins_a_shared_lever(
    team_prepared: Prepared, team_twin: CausalTwin
) -> None:
    menv = _menv(team_twin, team_prepared, _shared_price(team_twin), lang="fr")
    assert menv.deciders["price"] == ("commercial", "approvisionnement")
    state = menv.reset(3)
    combo, overrides = menv.combine(state, {"commercial": {"price": 11}, "approvisionnement": {}})
    assert combo["price"] == 11 and not overrides
    combo, overrides = menv.combine(state, {"approvisionnement": {"price": 8}})
    assert combo["price"] == 8 and not overrides  # the first agent keeps: the second decides
    decisions = {"commercial": {"price": 11}, "approvisionnement": {"price": 9}}
    menv.step(state, decisions)
    entry = state.log[-1]
    assert entry["overrides"] == [
        {
            "lever": "price",
            "agent": "approvisionnement",
            "value": 9.0,
            "winner": "commercial",
            "applied": 11.0,
        }
    ]
    assert state.inner.target["price"] == 11
    notice = menv.render(state, "approvisionnement")
    assert "price : tu demandais 9, commercial a décidé 11 (il passe en premier)" in notice
    assert not state.notices["commercial"]
    menv.step(state, {"commercial": {"price": 11}, "approvisionnement": {"price": 11}})
    assert not state.log[-1]["overrides"]  # the same level is no conflict


def test_rewards_split_the_ledger(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared)
    state = menv.reset(5)
    plan = [{"commercial": {"promo": 1}, "approvisionnement": {"commande": 150}}, {}, {}]
    while not menv.done(state):
        team, rewards = menv.step(state, plan.pop(0) if plan else {})
        entry = _sys(state).ledger[-1]
        assert team == pytest.approx(entry["net"])
        # commercial: objective - action costs; purchasing: -orders - holding - lost + salvage
        split = entry["objective"] - entry["action_costs"]
        assert rewards["commercial"] == pytest.approx(split)
        own = -entry["orders"] - entry["holding"] - entry["lost_objective"]
        assert rewards["approvisionnement"] == pytest.approx(own + entry.get("salvage", 0.0))
    assert sum(state.totals.values()) == pytest.approx(
        state.inner.total - sum(e["lost_objective"] + e["events"] for e in _sys(state).ledger)
    )
    # a team weight and the costs of one's own levers
    m = team_twin.spec.multiagent
    objective = replace(m.agents[0].objective, team=1.0, ledger=(), lever_costs=True)
    other = replace(m, agents=(replace(m.agents[0], objective=objective), m.agents[1]))
    menv = _menv(team_twin, team_prepared, other)
    state = menv.reset(5)
    team, rewards = menv.step(state, {"commercial": {"promo": 1}})
    assert rewards["commercial"] == pytest.approx(team)  # the promotion awaits approval
    state.inner.applied["promo"] = 1.0  # as if approved: its cost falls on its decider
    team, rewards = menv.step(state, {})
    assert rewards["commercial"] == pytest.approx(team - 40.0)
    assert "moins le coût de tes leviers" not in menv.objective_text("commercial", "en")


def test_messages_reach_their_recipients_next_period(
    team_prepared: Prepared, team_twin: CausalTwin
) -> None:
    m = replace(team_twin.spec.multiagent, max_chars=12)
    menv = _menv(team_twin, team_prepared, m, lang="fr")
    state = menv.reset(3)
    t0 = state.t
    with pytest.raises(ValueError, match="destinataire inconnu"):
        menv.step(state, {}, {"commercial": [{"to": "direction", "text": "x"}]})
    with pytest.raises(ValueError, match="destinataire inconnu"):
        menv.step(state, {}, {"commercial": [{"to": "commercial", "text": "x"}]})
    with pytest.raises(ValueError, match="au plus 2 messages"):
        menv.step(state, {}, {"commercial": [{"text": "a"}, {"text": "b"}, {"text": "c"}]})
    with pytest.raises(ValueError, match="non-empty text"):
        menv.step(state, {}, {"commercial": [{"to": "all", "text": "  "}]})
    assert state.t == t0 and not state.log  # a refused step changes nothing
    menv.step(state, {}, {"commercial": [{"to": "all", "text": "promo\ndemain   matin, merci"}]})
    assert state.inbox["approvisionnement"] == [{"from": "commercial", "text": "promo demain"}]
    assert state.inbox["commercial"] == []
    assert "- de commercial: promo demain" in menv.render(state, "approvisionnement")
    menv.step(state, {})
    assert state.inbox["approvisionnement"] == []  # delivered once


def test_clones_are_independent(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared)
    state = menv.reset(4)
    menv.step(state, {"commercial": {"price": 11}}, {"commercial": [{"text": "hausse"}]})
    branch = state.clone()
    menv.step(branch, {"approvisionnement": {"commande": 50}})
    assert branch.t == state.t + 1
    assert state.inbox["approvisionnement"] and not branch.inbox["approvisionnement"]
    assert len(state.log) == 1 and state.totals != branch.totals


# -- grading -------------------------------------------------------------------------------------
def test_team_and_agent_regrets_are_exact(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared)
    state = menv.reset(6)
    menv.step(state, {"approvisionnement": {"commande": 50}})
    found = menv.windows(state, 3)
    exact = counterfactual_returns(menv.env, state.inner, 3)
    for a, (team, _) in found.items():
        assert team == pytest.approx(exact[a])
    decisions = {"commercial": {"price": 9}, "approvisionnement": {"commande": 0}}
    grades = menv.grade(state, decisions, found)
    chosen = menv.joint_action(state, decisions)
    assert grades["team_regret"] == pytest.approx(
        max(t for t, _ in found.values()) - found[chosen][0]
    )
    assert grades["team_regret"] >= 0 and all(r >= -1e-9 for r in grades["regret"].values())
    best = max(
        menv.agent_choices(state, "approvisionnement"),
        key=lambda c: found[menv.joint_action(state, {**decisions, "approvisionnement": c})][1][
            "approvisionnement"
        ],
    )
    again = menv.grade(state, {**decisions, "approvisionnement": best}, found)
    assert again["regret"]["approvisionnement"] == pytest.approx(0.0, abs=1e-9)


def test_reference_policies_and_report(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared, horizon=7)
    episodes = episode_set([menv.env.scenario_name], 3, seed=2)
    refs = run_references(
        episodes, {menv.env.scenario_name: menv}, REFERENCES, horizon=3, samples=2, regret_horizon=3
    )
    rep = report(episodes, refs, list(menv.order), settings={"length": 7})
    rows = rep["policies"]
    assert set(rows) == set(REFERENCES)
    assert rows["oracle"]["team_regret_per_decision"]["mean"] == pytest.approx(0.0, abs=1e-9)
    assert rows["keep"]["normalized"]["mean"] == pytest.approx(0.0)
    assert all(r["conflicts_per_episode"] == 0 for r in rows.values())  # no shared lever
    assert rep["price_of_anarchy"] is not None
    text = render_report(rep)
    assert "Prix de la décentralisation" in text and "approvisionnement : regret" in text
    for record in refs["random"].values():
        assert record["return"] == pytest.approx(sum(s["team_reward"] for s in record["steps"]))
    # the same seeds give the same episodes
    again = run_references(
        episodes[:1], {menv.env.scenario_name: menv}, ("forecast_self",), 3, 2, 3
    )
    first = refs["forecast_self"][episodes[0].id]
    assert again["forecast_self"][episodes[0].id]["return"] == first["return"]


# -- model agents --------------------------------------------------------------------------------
def _scripted(replies: Sequence[str]) -> Any:
    queue = list(replies)
    prompts: list[str] = []

    def backend(messages: Sequence[dict[str, Any]]) -> Completion:
        prompts.append(str(messages[-1]["content"]))
        text = queue.pop(0) if queue else '{"price": 10}'
        return Completion(text, "end_turn", 100, 20, "scripted")

    backend.prompts = prompts  # type: ignore[attr-defined]
    return backend


def test_model_agents_beside_a_reference(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared, horizon=4, lang="fr")
    backend = _scripted(
        [
            '{"price": 12}',  # outside the role: asked again with the reason
            'Je monte le prix.\n{"price": 11, "messages": [{"to": "approvisionnement", '
            '"text": "hausse de prix demain"}]}',
            "pas de JSON",
            "toujours pas",  # two refusals: the agent keeps its decisions this period
        ]
    )
    episode = episode_set([menv.env.scenario_name], 1, seed=4)[0]
    keep = reference_policy("keep", 3, 2)(menv, episode.seed)
    record = run_multi_episode(menv, episode, keep, {"commercial": model_agent(backend)}, 3)
    first, second = record["steps"][0], record["steps"][1]
    assert first["decisions"]["commercial"] == {"price": 11}
    assert first["agents"]["commercial"]["calls"] == 2
    assert "hors des limites" in first["agents"]["commercial"]["refusals"][0]
    assert first["messages"] == [
        {"from": "commercial", "to": "approvisionnement", "text": "hausse de prix demain"}
    ]
    assert second["agents"]["commercial"]["fallback"] is True
    assert second["decisions"]["commercial"] == {}
    assert record["messages"] == 1 and set(first["agents"]) == {"commercial"}
    assert "hors des limites" in backend.prompts[1]  # the reason goes back to the model
    rep = report(
        [episode],
        {"keep": {episode.id: record}, "oracle": {episode.id: record}},
        list(menv.order),
        {episode.id: record},
        "scripted",
    )
    proto = rep["policies"]["model"]["protocol"]["commercial"]
    assert proto["calls"] == 6 and proto["fallback_share"] == pytest.approx(0.25)
    assert rep["usage"]["input_tokens"] == 600


# -- server and export ---------------------------------------------------------------------------
def test_server_multi_routes(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    menv = _menv(team_twin, team_prepared, horizon=3)
    service = EnvService([menv.env])
    status, spec = service.handle("GET", "/spec", {})
    assert spec["multiagent"]["priority"] == ["commercial", "approvisionnement"]
    status, body = service.handle("POST", "/multi/reset", {"seed": 3})
    assert status == 200 and set(body["agents"]) == {"commercial", "approvisionnement"}
    sid = body["session"]
    assert "price" not in body["agents"]["approvisionnement"]["text"]
    status, err = service.handle("POST", "/step", {"session": sid, "action": "{}"})
    assert status == 409 and "multi" in err["error"]
    status, err = service.handle(
        "POST", "/multi/step", {"session": sid, "decisions": {"approvisionnement": {"price": 9}}}
    )
    assert status == 400 and "approvisionnement does not decide price" in err["error"]
    step = {
        "session": sid,
        "decisions": {"commercial": {"price": 11}},
        "messages": {"commercial": [{"to": "all", "text": "hausse"}]},
    }
    status, body = service.handle("POST", "/multi/step", step)
    assert status == 200 and set(body["rewards"]) == {"commercial", "approvisionnement"}
    assert body["agents"]["approvisionnement"]["observation"]["messages"][0]["text"] == "hausse"
    status, view = service.handle("POST", "/multi/observe", {"session": sid, "agent": "commercial"})
    assert status == 200 and view["observation"]["levers"]["price"]["current"] == 11
    status, closed = service.handle("POST", "/close", {"session": sid})
    assert set(closed["totals"]) == {"commercial", "approvisionnement"}
    single = service.handle("POST", "/reset", {"seed": 1})[1]["session"]
    status, err = service.handle("POST", "/multi/step", {"session": single, "decisions": {}})
    assert status == 409


def test_export_writes_one_dialogue_per_agent(
    team_prepared: Prepared, team_twin: CausalTwin
) -> None:
    menv = _menv(team_twin, team_prepared, horizon=4, lang="fr")
    records = chat_episodes(menv, 2, 3, np.random.default_rng(0), {"scenario": "historical"})
    assert [r["agent"] for r in records] == ["commercial", "approvisionnement"] * 2
    assert records[0]["group"] == records[1]["group"] != records[2]["group"]
    for r in records:
        assert r["messages"][0]["role"] == "system" and len(r["messages"]) == 1 + 2 * 4
        own = set(menv.agents[r["agent"]].levers)
        for m in r["messages"][2::2]:
            answer = json.loads(m["content"])
            messages = answer.pop("messages", [])
            assert set(answer) == own
            assert all(x["to"] == "all" and x["text"].startswith("Je change") for x in messages)
        assert np.isfinite(r["return_team"]) and np.isfinite(r["return_agent_keep"])


def test_an_inactive_section_is_refused(team_prepared: Prepared, team_twin: CausalTwin) -> None:
    with pytest.raises(ValueError, match="no multiagent"):
        _menv(team_twin, team_prepared, MultiAgent())
    agents = (AgentSpec("seul", ("price",)),)
    menv = _menv(team_twin, team_prepared, MultiAgent(agents, max_messages=0))
    state = menv.reset(1)
    assert len(menv.joint_actions(state)) == len(menv.env.levels["price"])  # others keep
    turn = Turn({"price": 11.0})
    menv.step(state, {"seul": turn.levels})
    with pytest.raises(ValueError, match="at most 0 messages"):
        menv.step(state, {}, {"seul": [{"text": "x"}]})


def test_cli_multi(team_info: dict[str, Any], tmp_path: Path) -> None:
    from causaltwin.__main__ import main
    from causaltwin.export import ExportConfig
    from causaltwin.multiagent import run_model
    from causaltwin.pipeline import make_envs

    work, out = tmp_path / "work", tmp_path / "multi"
    spec = str(team_info["spec"])
    common = ["--spec", spec, "--workdir", str(work), "--demo-key", "--out", str(out)]
    small = ["--n-episodes", "2", "--length", "3", "--samples", "2", "--regret-horizon", "2"]
    main(["multi", *common, "--model", "none", *small, "--plan-horizon", "2"])
    rep = json.loads((out / "report.json").read_text())
    assert rep["graded"] == 2 and set(rep["policies"]) == set(REFERENCES)
    meta = (out / "references.meta.json").read_text()
    prepared = prepare(load_spec(spec), DEMO_KEY, True)
    twin = CausalTwin.from_dict(prepared.spec, json.loads((work / "twin.json").read_text()))
    envs = {}
    for e in make_envs(twin, prepared.panel, ExportConfig(), 3):
        assert isinstance(e, SystemsEnv)
        envs[e.scenario_name] = MultiAgentEnv(e)
    eps = episode_set(list(envs), 2)
    others = reference_policy("keep", 2, 2)
    agent = model_agent(_scripted([]))
    counts = run_model(eps, envs, agent, ["commercial"], others, out / "episodes.jsonl", 2)
    assert counts["completed"] == 2
    main(
        [
            "multi", *common, "--model", "scripted", "--agents", "commercial", "--others", "keep",
            "--report-only", *small, "--plan-horizon", "2",
        ]
    )  # fmt: skip
    rep = json.loads((out / "report.json").read_text())
    assert rep["policies"]["model"]["protocol"]["commercial"]["decisions"] == 6
    assert rep["settings"]["controlled"] == ["commercial"]
    assert (out / "references.meta.json").read_text() == meta
    assert "Le modèle joue : commercial" in (out / "report.md").read_text()
    with pytest.raises(SystemExit, match="unknown agents"):
        main(["multi", *common, "--model", "x", "--agents", "chef", *small])
    main(["multi", *common, "--model", "x", "--dry-run", "--price-in", "4", "--price-out", "20"])
