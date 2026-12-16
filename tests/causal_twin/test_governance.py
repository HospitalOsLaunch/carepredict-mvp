"""Governance: roles, attribute limits, approvals with delay and refusal by non-player actors."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.demo import retail_gov
from causaltwin.dynamics import EventState, redraw_future
from causaltwin.episodes import episode_set, report, run_references
from causaltwin.pipeline import Prepared, prepare
from causaltwin.privacy import DEMO_KEY, mask_spec
from causaltwin.protocol import counterfactual_returns
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService
from causaltwin.spec import (
    Actor,
    Approval,
    Condition,
    Governance,
    Limit,
    Role,
    SpecError,
    load_spec,
    spec_from_dict,
)
from causaltwin.systems import END_PERIOD, SystemsEnv, SystemsState, ToolSession, system_tools

ALL = Role("gerant", levers=("*",))


@pytest.fixture(scope="module")
def gov_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail_gov(tmp_path_factory.mktemp("retail_gov"), seed=0)


@pytest.fixture(scope="module")
def gov_prepared(gov_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(gov_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="module")
def gov_twin(gov_prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(gov_prepared.spec, gov_prepared.panel, gov_prepared.experiments)


def _env(
    twin: CausalTwin,
    prepared: Prepared,
    governance: Governance | None = None,
    horizon: int = 10,
    **kw: Any,
) -> SystemsEnv:
    """The demo's systems under `governance` (the demo's own by default)."""
    if governance is not None:
        twin = copy.copy(twin)
        twin.spec = replace(twin.spec, governance=governance)
    kw.setdefault("mode", "augmented")
    kw.setdefault("noise", "gaussian")
    return SystemsEnv(twin, prepared.panel, horizon=horizon, **kw)


def _approve(lever: str = "promo", delay: int = 1, above: float = 0.5, **actor: Any) -> Governance:
    """Every lever permitted; `lever` above `above` needs the agreement of one actor."""
    return Governance(
        role="gerant",
        roles=(ALL,),
        approvals=(Approval(lever, "chef", above=above, delay=delay),),
        actors=(Actor("chef", **actor),),
    )


def _s(state: Any) -> SystemsState:
    assert isinstance(state, SystemsState)
    return state


def _act(env: SystemsEnv, state: Any, **levels: float) -> int:
    return env.action_index(levels, env.keep_levels(state))


def _kinds(state: SystemsState, *kinds: str) -> list[dict[str, Any]]:
    return [e for e in state.log if e["kind"] in kinds]


# -- spec ------------------------------------------------------------------------------------------
def test_spec_round_trip_and_validation(gov_info: dict[str, Any]) -> None:
    path = Path(gov_info["spec"])
    spec = load_spec(path)
    g = spec.governance
    assert g.role == "gerant" and g.roles[0].limits == (Limit("price", 9.0, 11.0, 1.0),)
    assert g.actors[0].refuse_if == (Condition("stock", 60.0, above=False),)
    assert spec_from_dict(spec.to_dict(), str(path.parent)) == spec
    data: dict[str, Any] = json.loads(path.read_text())
    data.pop("governance")
    assert "governance" not in spec_from_dict(data, str(path.parent)).to_dict()

    def problems(**changes: Any) -> str:
        bad = copy.deepcopy(json.loads(path.read_text()))
        for key, value in changes.items():
            section, _, field = key.partition("__")
            if field:
                bad["governance"][section][0][field] = value
            else:
                bad["governance"][section] = value
        with pytest.raises(SpecError) as err:
            spec_from_dict(bad, str(path.parent))
        return str(err.value)

    assert "not among the roles" in problems(role="directeur")
    assert "not a lever" in problems(roles__levers=["price", "demand"])
    assert "reversed" in problems(roles__limits={"price": {"min": 11, "max": 9}})
    assert "decided anew" in problems(roles__limits={"commande": {"max_step": 50}})
    assert "unknown approver" in problems(approvals__approver="personne")
    assert "approve_rate" in problems(actors__approve_rate=1.5)
    assert "unknown variable" in problems(actors__refuse_if=[{"variable": "x", "threshold": 1}])
    assert "two approval rules" in problems(
        approvals=[
            {"lever": "promo", "approver": "controle_gestion"},
            {"lever": "promo", "approver": "direction_regionale"},
        ]
    )
    assert "share a name" in problems(actors__name="gerant")


# -- roles and limits ------------------------------------------------------------------------------
def test_role_limits_shape_the_legal_actions(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, lang="fr")
    s = _s(env.reset(3))
    prices = {env.action_table[a]["price"] for a in env.legal_actions(s)}
    assert prices == {9.0, 10.0, 11.0}  # the price list has 8 to 12
    assert env.default_action(s) in env.legal_actions(s)  # keeping is always legal
    assert "hors des limites du rôle gerant (9, 10, 11)" in env.why_illegal(
        s, _act(env, s, price=12.0)
    )
    env.step(s, _act(env, s, price=11.0))
    prices = {env.action_table[a]["price"] for a in env.legal_actions(s)}
    assert prices == {10.0, 11.0}  # at most 1 per decision, from the decision 11
    assert "dépasse la limite de 1" in env.why_illegal(s, _act(env, s, price=9.0))
    with pytest.raises(ValueError, match="dépasse"):
        env.step(s, _act(env, s, price=9.0))
    text = env.render(s)
    assert "Gouvernance (rôle gerant)" in text and "price (9, 10, 11; au plus 1" in text


def test_a_lever_outside_the_role_only_keeps_its_decision(
    gov_prepared: Prepared, gov_twin: CausalTwin
) -> None:
    role = Role("vendeur", levers=("promo", "commande"))
    env = _env(gov_twin, gov_prepared, Governance(role="vendeur", roles=(role,)))
    s = _s(env.reset(3))
    legal = env.legal_actions(s)
    assert {env.action_table[a]["price"] for a in legal} == {s.target["price"]}
    assert "not permitted for role vendeur" in env.why_illegal(s, _act(env, s, price=9.0))
    assert "leviers" not in env.render(s) and "levers you may not change: price" in env.render(s)
    names = [t["function"]["name"] for t in system_tools(env)]
    assert "erp_set" not in names and {"crm_set", "stock_order"} <= set(names)


def test_behaviour_is_made_feasible(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    tight = Role("gerant", levers=("*",), limits=(Limit("price", 10.0, 11.0, 1.0),))
    for governance in (None, Governance(role="gerant", roles=(tight,))):
        for mode in ("augmented", "replay"):
            env = _env(gov_twin, gov_prepared, governance, horizon=14, mode=mode)
            for seed in range(4):
                s = env.reset(seed)
                while not env.done(s):
                    action = env.behaviour_action(s)
                    assert action in env.legal_actions(s), env.why_illegal(s, action)
                    env.step(s, action)


# -- approvals -------------------------------------------------------------------------------------
def test_an_approved_change_waits_for_the_answer(
    gov_prepared: Prepared, gov_twin: CausalTwin
) -> None:
    env = _env(gov_twin, gov_prepared, _approve(approve_message="bonne idée"), lang="fr")
    s = _s(env.reset(3))
    t0 = s.t
    env.step(s, _act(env, s, promo=1.0))
    assert s.applied["promo"] == 1.0  # agreed at t0 + 1, promo has no lead time
    kinds = [e["kind"] for e in s.log if e.get("name") == "promo"]
    assert kinds == ["requested", "approved", "applied"]
    assert _kinds(s, "approved")[0] == {
        "t": t0 + 1,
        "name": "promo",
        "value": 1,
        "by": "chef",
        "kind": "approved",
        "due": t0 + 1,
    }
    assert env.observe(s)["events"] == [
        "promo = 1 soumis à chef",
        "chef donne son accord : promo = 1: bonne idée",
    ]

    env = _env(gov_twin, gov_prepared, _approve(delay=2))
    s = _s(env.reset(3))
    env.step(s, _act(env, s, promo=1.0))
    assert s.applied["promo"] == 0.0 and "promo" in s.requests
    frozen = env.observe(s)["frozen"]["promo"]
    assert frozen["reason"] == "awaiting chef"
    assert {env.action_table[a]["promo"] for a in env.legal_actions(s)} == {0.0}
    pending = env.observe(s)["governance"]["pending"]
    assert pending == [
        {"lever": "promo", "value": 1, "approver": "chef", "answer": frozen["until"]}
    ]
    assert env.system_view(s, env.by_name["crm"])["levers"]["promo"]["awaiting_approval"]
    assert "Requests awaiting an answer" in env.render(s)
    env.step(s, env.default_action(s))
    assert s.applied["promo"] == 1.0 and not s.requests


def test_an_answer_without_delay_applies_at_once(
    gov_prepared: Prepared, gov_twin: CausalTwin
) -> None:
    env = _env(gov_twin, gov_prepared, _approve(delay=0))
    s = _s(env.reset(3))
    t0 = s.t
    env.step(s, _act(env, s, promo=1.0))
    assert _kinds(s, "approved")[0]["t"] == t0 and _kinds(s, "applied")[0]["t"] == t0
    assert not [m for m in env.observe(s)["events"] if "submitted" in m]


def test_refusals(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    def refuse(**actor: Any) -> tuple[SystemsEnv, SystemsState]:
        env = _env(gov_twin, gov_prepared, _approve(**actor))
        s = _s(env.reset(3))
        env.step(s, _act(env, s, promo=1.0))
        assert s.applied["promo"] == 0.0 and s.target["promo"] == 0.0
        return env, s

    env, s = refuse(refuse_if=(Condition("stock", 1e9, above=False),), refuse_message="non")
    assert _kinds(s, "refused")[0]["why"] == "condition"
    assert (
        "chef refuses promo = 1 (units on hand in stock < 1e+09): non" in env.observe(s)["events"]
    )
    assert env.default_action(s) in env.legal_actions(s)  # the lever is free again
    assert _kinds(refuse(quota=0)[1], "refused")[0]["why"] == "quota"
    assert _kinds(refuse(approve_rate=0.0)[1], "refused")[0]["why"] == "chance"
    env, s = refuse(quota=0, hidden=True)
    assert env.observe(s)["events"][-1] == "chef refuses promo = 1"  # no reason given
    assert "criteria unknown" in env.render(s)
    env, s = refuse(refuse_if=(Condition("temperature", -1e9),))  # observed variable
    assert _kinds(s, "refused")[0]["why"] == "condition"


def test_quota_counts_agreements(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, _approve(quota=1), horizon=14)
    s = _s(env.reset(3))
    s.stock["stock"] = 1e4  # no stock-out freezes the promotions
    while not env.done(s):
        want = 0.0 if s.target["promo"] else 1.0
        action = _act(env, s, promo=want)
        env.step(s, action if action in env.legal_actions(s) else env.default_action(s))
    whys = [e.get("why") for e in _kinds(s, "approved", "refused")]
    assert whys[0] is None and set(whys[1:]) == {"quota"}
    assert env.observe(env.reset(3))["governance"]["approvals_left"] == {"chef": 1}


def test_an_agreed_order_is_placed_when_agreed(
    gov_prepared: Prepared, gov_twin: CausalTwin
) -> None:
    env = _env(gov_twin, gov_prepared, _approve(lever="commande", above=100.0))
    s = _s(env.reset(3))
    t0 = s.t
    env.step(s, _act(env, s, commande=150.0))
    assert not _kinds(s, "ordered") and s.applied["commande"] == 150.0
    assert {env.action_table[a]["commande"] for a in env.legal_actions(s)} == {0.0}
    env.step(s, env.default_action(s))  # nothing more to decide on the order this period
    assert [(e["t"], e["value"]) for e in _kinds(s, "ordered")] == [(t0 + 1, 150)]
    assert s.applied["commande"] == 0.0 and env.default_action(s) in env.legal_actions(s)
    small = _act(env, s, commande=50.0)
    env.step(s, small)  # below the threshold: no approval
    assert _kinds(s, "ordered")[-1]["value"] == 50


def test_unanswered_requests_are_logged_at_the_end(
    gov_prepared: Prepared, gov_twin: CausalTwin
) -> None:
    env = _env(gov_twin, gov_prepared, _approve(delay=5), horizon=3)
    s = _s(env.reset(3))
    env.step(s, _act(env, s, promo=1.0))
    while not env.done(s):
        env.step(s, env.default_action(s))
    assert _kinds(s, "unanswered")[0]["name"] == "promo" and not s.requests


# -- common random numbers -------------------------------------------------------------------------
def test_answers_are_common_random_numbers(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, _approve(approve_rate=0.5), horizon=14)
    a, b = _s(env.reset(11)), _s(env.reset(11))
    assert a.draws is not None and b.draws is not None
    assert np.array_equal(a.draws, b.draws) and a.draws.shape == (1, a.stop)
    other = _s(env.reset(12)).draws
    assert other is not None and not np.array_equal(a.draws, other)
    answers = set()
    for seed in range(12):
        s = _s(env.reset(seed))
        env.step(s, _act(env, s, promo=1.0))
        answers |= {e["kind"] for e in _kinds(s, "approved", "refused")}
        branch = _s(env.clone(s))
        assert branch.draws is s.draws  # shared, never written in place
    assert answers == {"approved", "refused"}
    s = env.reset(5)
    returns = counterfactual_returns(env, s, 4)
    request = _act(env, s, promo=1.0)
    branch = _s(env.clone(s))
    total = env.step(branch, request)
    for _ in range(3):
        total += env.step(branch, env.default_action(branch))
    assert returns[request] == pytest.approx(total + env.terminal_value(branch), abs=1e-9)


def test_forecasts_redraw_the_future_answers(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, _approve(approve_rate=0.5), horizon=14)
    s = _s(env.reset(2))
    for _ in range(3):
        env.step(s, env.default_action(s))
    assert s.draws is not None
    kept = s.draws.copy()
    branch = _s(env.clone(s))
    assert isinstance(branch, EventState)
    redraw_future(env, branch, np.random.default_rng(0))
    assert branch.draws is not None and np.array_equal(s.draws, kept)
    assert np.array_equal(branch.draws[:, : s.t], kept[:, : s.t])
    assert not np.array_equal(branch.draws[:, s.t :], kept[:, s.t :])


# -- tools, server, privacy, episodes --------------------------------------------------------------
def test_tools_follow_the_role(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, lang="fr")
    tools = {t["function"]["name"]: t["function"] for t in system_tools(env)}
    assert tools["erp_set"]["parameters"]["properties"]["price"]["enum"] == [9, 10, 11]
    s = env.reset(3)
    session = ToolSession(env, s)
    with pytest.raises(ValueError, match="hors des limites"):
        session.call("erp_set", {"price": 12})
    assert session.call("erp_set", {"price": 11})["staged"] == {"price": 11.0}
    assert session.call("stock_view")["permitted"] == [0, 50, 100, 150]
    _s(s).stock["stock"] = 200.0  # management control refuses above 90 on hand
    session.call("stock_order", {"quantity": 150})
    events = session.call(END_PERIOD)["events"]  # the answer comes before the next decision
    assert events[0] == "commande = 150 soumis à controle_gestion"
    refusal = "controle_gestion refuse commande = 150 (unités disponibles dans stock > 90)"
    assert refusal in events and "price = 11 désormais appliqué" in events

    service = EnvService([env])
    sid = service.handle("POST", "/reset", {"seed": 3})[1]["session"]
    tool = {"session": sid, "name": "erp_set", "arguments": {"price": 8}}
    status, body = service.handle("POST", "/tool", tool)
    assert status == 400 and "hors des limites" in body["error"]
    status, spec = service.handle("GET", "/spec", {})
    assert spec["generation"]["governance"]["role"] == "gerant"


def test_privacy_masks_and_renames_governance(gov_info: dict[str, Any]) -> None:
    path = Path(gov_info["spec"])
    masked, _ = mask_spec(load_spec(path), {"demand": 2.0, "price": 0.5})
    g = masked.governance
    assert g.roles[0].limits[0] == Limit("price", 4.5, 5.5, 0.5)
    assert g.approvals[1].above == pytest.approx(200.0)  # an order counts units of demand
    assert g.actors[0].refuse_if[0].threshold == pytest.approx(120.0)  # units on hand
    data: dict[str, Any] = json.loads(path.read_text())
    data["governance"]["actors"][0].update(
        {"name": "Marie Dupont", "refuse_message": "Marie Dupont refuse les promo sans stock"}
    )
    data["governance"]["approvals"][0]["approver"] = "Marie Dupont"
    data["privacy"]["aliases"] = {"Marie Dupont": "direction_a", "promo": "lever_a"}
    prepared = prepare(spec_from_dict(data, str(path.parent)), DEMO_KEY, True)
    g = prepared.spec.governance
    assert g.actors[0].name == "direction_a" and g.approvals[0].approver == "direction_a"
    assert g.approvals[0].lever == "lever_a" and "lever_a" in g.roles[0].levers
    assert g.actors[0].refuse_message == "direction_a refuse les lever_a sans stock"
    assert "Marie" not in json.dumps(prepared.spec.to_dict())


def test_episode_references_under_governance(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, horizon=8)
    episodes = episode_set([env.scenario_name], 3, seed=1)
    refs = run_references(
        episodes, {env.scenario_name: env}, horizon=3, samples=2, regret_horizon=3
    )
    rows = report(episodes, refs)["policies"]
    assert rows["oracle"]["regret_per_decision"]["mean"] == pytest.approx(0.0, abs=1e-9)
    assert all(np.isfinite(r["return"]["mean"]) for r in rows.values())
    assert any(e["events"].get("requested") for e in refs["behaviour"].values())


def test_without_governance_nothing_changes(gov_prepared: Prepared, gov_twin: CausalTwin) -> None:
    env = _env(gov_twin, gov_prepared, Governance())
    s = env.reset(3)
    assert "governance" not in env.info() and "governance" not in env.observe(s)
    assert env.permitted is None and _s(s).draws is None
    assert "Gouvernance" not in env.render(s) and "Governance" not in env.render(s)
