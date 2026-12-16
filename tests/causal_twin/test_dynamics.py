"""Event layer: lead times, switch costs, irreversibility, delayed rules, look-ahead."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.dynamics import EventState, EventTwinEnv
from causaltwin.env import TwinEnv
from causaltwin.export import ExportConfig
from causaltwin.pipeline import Prepared, make_envs
from causaltwin.privacy import DEMO_KEY, mask_spec
from causaltwin.protocol import counterfactual_returns
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService
from causaltwin.spec import Dynamics, LeverDynamics, Rule, SpecError, load_spec, spec_from_dict

PROMO_ON = {"promo": 1, "price": 10}


def _env(
    twin: CausalTwin, prepared: Prepared, dynamics: Dynamics, horizon: int = 8, **kw: Any
) -> EventTwinEnv:
    other = copy.copy(twin)
    other.spec = replace(twin.spec, dynamics=dynamics)
    kw.setdefault("mode", "augmented")
    kw.setdefault("noise", "gaussian")
    return EventTwinEnv(other, prepared.panel, horizon=horizon, **kw)


def _ev(state: Any) -> EventState:
    assert isinstance(state, EventState)
    return state


def _kinds(env: EventTwinEnv, state: Any, kind: str) -> list[dict[str, Any]]:
    return [e for e in env.events(state) if e["kind"] == kind]


def test_lead_time_and_switch_cost(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    lever = LeverDynamics("price", delay=2, switch_cost=7.0)
    env = _env(retail_twin, retail_prepared, Dynamics(levers=(lever,)))
    free = _env(retail_twin, retail_prepared, Dynamics(levers=(LeverDynamics("price", delay=2),)))
    s, f = env.reset(4), free.reset(4)
    t0 = s.t
    high = env.action_index({"promo": 0, "price": 12})
    rewards, base = [env.step(s, high)], [free.step(f, high)]
    assert s.values["price"][0, t0] == 10  # decided, not yet applied
    assert env.observe(s)["in_flight"][0]["lever"] == "price"
    for _ in range(3):
        rewards.append(env.step(s, env.default_action(s)))  # keep: the decision stands
        base.append(free.step(f, free.default_action(f)))
    assert s.values["price"][0, t0 + 1] == 10 and s.values["price"][0, t0 + 2] == 12
    applied = _kinds(env, s, "applied")
    assert [(e["t"], e["value"]) for e in applied] == [(t0 + 2, 12)]
    # the switch cost reaches the reward of the period where the change applies, only there
    assert np.allclose(np.subtract(rewards, base), [0.0, 0.0, -7.0, 0.0])
    assert s.total == pytest.approx(sum(rewards))


def test_irreversible_lever(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    lever = LeverDynamics("promo", irreversible=True, commit=3)
    env = _env(retail_twin, retail_prepared, Dynamics(levers=(lever,)))
    s = env.reset(2)
    t0 = s.t
    env.step(s, env.action_index(PROMO_ON))
    off = env.action_index({"promo": 0, "price": 10})
    assert off not in env.legal_actions(s)
    assert "frozen" in env.why_illegal(s, off)
    with pytest.raises(ValueError, match="frozen"):
        env.step(s, off)
    assert env.action_table[env.default_action(s)]["promo"] == 1
    while s.t < t0 + 3:
        env.step(s, env.default_action(s))
    assert off in env.legal_actions(s)  # committed for 3 periods, then free
    forever = _env(
        retail_twin, retail_prepared, Dynamics(levers=(LeverDynamics("promo", irreversible=True),))
    )
    s = forever.reset(2)
    forever.step(s, forever.action_index(PROMO_ON))
    while not forever.done(s):
        assert all(forever.action_table[a]["promo"] == 1 for a in forever.legal_actions(s))
        forever.step(s, forever.default_action(s))


def test_irreversible_application_cancels_changes_in_flight(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    lever = LeverDynamics("promo", delay=2, irreversible=True)
    env = _env(retail_twin, retail_prepared, Dynamics(levers=(lever,)))
    s = env.reset(6)
    t0 = s.t
    env.step(s, env.action_index(PROMO_ON))  # arrives at t0 + 2
    env.step(s, env.action_index({"promo": 0, "price": 10}))  # second thoughts, at t0 + 3
    assert [e["kind"] for e in env.events(s) if e["name"] == "promo"] == [
        "decided",
        "decided",
        "applied",
        "blocked",
    ]
    assert env.observe(s)["in_flight"] == []
    while not env.done(s):
        env.step(s, env.default_action(s))
    assert np.all(s.values["promo"][0, t0 + 2 :] == 1)


def test_rule_schedules_fires_and_freezes(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    # a rule on a lever's own level makes the condition deterministic
    rule = Rule("audit", "promo", 0.5, delay=2, cost=100.0, lock=("price",), duration=2)
    env = _env(retail_twin, retail_prepared, Dynamics(rules=(replace(rule, announce=True),)))
    quiet = _env(retail_twin, retail_prepared, Dynamics(levers=(LeverDynamics("price"),)))
    s, q = env.reset(1), quiet.reset(1)
    t0 = s.t
    on = env.action_index(PROMO_ON)
    rewards, base = [env.step(s, on)], [quiet.step(q, on)]
    assert any("audit" in m for m in env.observe(s)["events"])  # announced when scheduled
    assert _kinds(env, s, "scheduled")[0]["due"] == t0 + 2
    rewards.append(env.step(s, on))  # still above: no second schedule (fires once per crossing)
    base.append(quiet.step(q, on))
    assert len(_kinds(env, s, "scheduled")) == 1
    assert env.observe(s)["frozen"]["price"]["reason"].endswith("audit")
    assert all(env.action_table[a]["price"] == 10 for a in env.legal_actions(s))
    rewards.append(env.step(s, on))
    base.append(quiet.step(q, on))
    assert np.allclose(np.subtract(rewards, base), [0.0, 0.0, -100.0])
    assert "price" in env.observe(s)["frozen"]  # frozen at t0 + 2 and t0 + 3
    env.step(s, env.action_index({"promo": 0, "price": 10}))  # clears: the rule re-arms
    assert "price" not in env.observe(s)["frozen"]
    env.step(s, on)
    assert len(_kinds(env, s, "scheduled")) == 2


def test_rule_averted_when_cleared_in_time(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    rule = Rule("audit", "promo", 0.5, delay=2, cost=100.0, cancel_if_cleared=True)
    env = _env(retail_twin, retail_prepared, Dynamics(rules=(rule,)))
    s = env.reset(1)
    env.step(s, env.action_index(PROMO_ON))
    env.step(s, env.action_index({"promo": 0, "price": 10}))  # repaired before it is due
    assert _kinds(env, s, "cancelled") and not _kinds(env, s, "fired")
    assert any("averted" in m for m in env.observe(s)["events"])


def test_consequences_past_the_horizon_are_charged(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    rule = Rule("audit", "promo", 0.5, delay=5, cost=50.0)
    env = _env(retail_twin, retail_prepared, Dynamics(rules=(rule,)), horizon=3)
    plain = env.plain()
    s, p = env.reset(9), plain.reset(9)
    on, off = env.action_index(PROMO_ON), 0
    gaps = []
    for action in (off, off, on):  # the event would fire two periods after the end
        gaps.append(env.step(s, action) - plain.step(p, action))
    assert env.done(s) and np.allclose(gaps, [0.0, 0.0, -50.0])
    assert _kinds(env, s, "charged_at_end")[0]["name"] == "audit"
    averted = _env(
        retail_twin,
        retail_prepared,
        Dynamics(rules=(replace(rule, cancel_if_cleared=True),)),
        horizon=3,
    )
    s = averted.reset(9)
    for action in (on, off, off):  # cleared before the end: nothing to settle
        averted.step(s, action)
    assert not _kinds(averted, s, "charged_at_end") and not _kinds(averted, s, "fired")


def test_deterministic_and_clones_share_the_future(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = make_envs(retail_twin, retail_prepared.panel, ExportConfig(horizon=10))[0]
    assert isinstance(env, EventTwinEnv)

    def episode(seed: int) -> tuple[list[float], list[dict[str, Any]]]:
        s = env.reset(seed)
        rewards = []
        while not env.done(s):
            rewards.append(env.step(s, env.behaviour_action(s)))
        return rewards, env.events(s)

    assert episode(11) == episode(11)
    s = env.reset(11)
    env.step(s, env.action_index(PROMO_ON))
    one, two = env.clone(s), env.clone(s)
    assert _ev(one).queue == _ev(s).queue and one is not s
    assert env.step(one, env.default_action(one)) == env.step(two, env.default_action(two))
    assert _ev(s).t == _ev(two).t - 1  # the original is untouched
    returns = counterfactual_returns(env, s, 4)
    assert returns == counterfactual_returns(env, s, 4)
    assert set(returns) == set(env.legal_actions(s))  # promo is committed: fewer actions
    assert len(returns) < len(env.action_table)


def test_preview_budget_cost_and_no_leak(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    dyn = Dynamics(levers=(LeverDynamics("price", delay=1),), preview_budget=2, preview_cost=3.0)
    env = _env(retail_twin, retail_prepared, dyn)
    s = env.reset(5)
    before = json.dumps(env.observe(s), sort_keys=True)
    values = {k: v.copy() for k, v in s.values.items()}
    on = env.action_index(PROMO_ON)
    with pytest.raises(ValueError, match="at least 1"):
        env.preview(s, on, steps=0)  # refused without using the budget
    first = env.preview(s, on, samples=6)
    assert first["previews_left"] == 1 and first["steps"] == s.stop - s.t
    assert first["samples"] == 6
    assert env.preview(s, on, samples=6)["projected_return"] == pytest.approx(
        first["projected_return"]
    )  # the same branches for every preview of a state: paired comparisons
    with pytest.raises(ValueError, match="no look-ahead"):
        env.preview(s, on)
    # the episode itself is untouched (same period, same values, same future)
    after = env.observe(s)
    after.pop("previews_left")
    expected = json.loads(before)
    expected.pop("previews_left")
    assert json.loads(json.dumps(after, sort_keys=True)) == expected
    assert all(np.array_equal(values[k], s.values[k], equal_nan=True) for k in values)
    twin_env = _env(retail_twin, retail_prepared, replace(dyn, preview_cost=0.0))
    r = twin_env.reset(5)
    assert env.step(s, on) == pytest.approx(twin_env.step(r, on) - 6.0)  # 2 previews × 3
    # a forecast, not the realized future: the branches redraw the noise
    realized = twin_env.reset(5)
    total = twin_env.step(realized, on)
    while not twin_env.done(realized):
        total += twin_env.step(realized, twin_env.default_action(realized))
    assert first["projected_return"] != pytest.approx(total, rel=1e-3)
    assert abs(first["projected_return"] - total) < 4 * first["projected_sd"] + 1.0
    none = _env(retail_twin, retail_prepared, Dynamics(levers=(LeverDynamics("price"),)))
    with pytest.raises(ValueError):
        none.preview(none.reset(0), 0)


def test_partial_actions_keep_current_levels(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = _env(retail_twin, retail_prepared, Dynamics(levers=(LeverDynamics("price", delay=1),)))
    s = env.reset(3)
    env.step(s, env.action_index({"promo": 0, "price": 12}))
    action = env.action_table[env.parse_action('{"promo": 1}', s)]
    assert action == {"promo": 1.0, "price": 12.0}  # price keeps its decision
    assert env.action_table[env.parse_action('{"promo": 1}')]["price"] == 10  # stateless


def test_replay_follows_the_record_despite_lead_times(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = _env(
        retail_twin,
        retail_prepared,
        Dynamics(levers=(LeverDynamics("price", delay=2),)),
        mode="replay",
        noise="bootstrap",
    )
    s = env.reset(0, entity=3, start=40)
    record = s.values["price"].copy()
    t0 = s.t
    while not env.done(s):
        env.step(s, env.behaviour_action(s))
    snapped = [env._snap("price", float(x)) for x in record[0, t0 + 2 :]]
    assert list(s.values["price"][0, t0 + 2 :]) == snapped


def test_text_interface(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    rule = Rule("rupture", "demand", 55.0, delay=2, cost=250.0, lock=("promo",), duration=3)
    hidden = Rule("controle", "price", 11.5, hidden=True)
    lever = LeverDynamics("promo", irreversible=True, commit=3)
    dyn = Dynamics(levers=(lever,), rules=(rule, hidden), preview_budget=2, preview_cost=5.0)
    env = _env(retail_twin, retail_prepared, dyn, lang="fr")
    s = env.reset(1)
    env.step(s, env.action_index(PROMO_ON))
    text = env.render(s)
    for words in (
        "Règles de fonctionnement",
        "si demand > 55 : rupture après 2 période(s), coût 250, gèle promo pendant 3",
        "Leviers gelés",
        "promo: irréversible, de nouveau libre",
        "Simulations d'anticipation restantes: 2 (coût unitaire 5)",
    ):
        assert words in text, words
    assert "controle" not in text  # a hidden rule is learned from its events
    assert env.info()["dynamics"]["rules"] == ["rupture"]
    assert env.info()["dynamics"]["hidden_rules"] == 1
    listed = [json.loads(line.split(" (")[0]) for line in text.splitlines() if line[:3] == "  {"]
    assert listed and all(a["promo"] == 1 for a in listed)
    assert '{"promo": 1, "price": 10} (par défaut' in text  # keep = the current decision


def test_spec_round_trip_and_validation(retail_info: dict[str, Any]) -> None:
    data: dict[str, Any] = json.loads(Path(retail_info["spec"]).read_text())
    spec = spec_from_dict(data)
    assert spec.dynamics.active and spec.dynamics.rules[0].name == "rupture"
    again = spec_from_dict(spec.to_dict())
    assert again.dynamics == spec.dynamics
    assert "dynamics" not in replace(spec, dynamics=Dynamics()).to_dict()

    def problems(dynamics: dict[str, Any], base: dict[str, Any] = data) -> str:
        with pytest.raises(SpecError) as info:
            spec_from_dict({**base, "dynamics": dynamics})
        return str(info.value)

    assert "not an action" in problems({"levers": {"demand": {"delay": 1}}})
    assert "commit applies" in problems({"levers": {"promo": {"commit": 2}}})
    rule = {"name": "r", "variable": "demand", "threshold": 1}
    assert "at least 1 period" in problems({"rules": [{**rule, "delay": 0}]})
    assert "not observed" in problems({"rules": [{**rule, "variable": "shock"}]})
    assert "'surface' is not an action" in problems({"rules": [{**rule, "lock": ["surface"]}]})
    assert "duplicate rule" in problems({"rules": [rule, rule]})
    untimed = {k: v for k, v in data.items() if k not in ("time", "freq")}
    assert "time column" in problems({"preview_budget": 1}, untimed)


def test_masking_and_aliases_cover_dynamics(retail_info: dict[str, Any]) -> None:
    from causaltwin.pipeline import prepare

    data: dict[str, Any] = json.loads(Path(retail_info["spec"]).read_text())
    base = load_spec(Path(retail_info["spec"]))
    masked, factor = mask_spec(base, {"demand": 2.0})
    assert masked.dynamics.rules[0].threshold == pytest.approx(110.0)
    assert masked.dynamics.rules[0].cost == pytest.approx(250.0 * factor)
    data["dynamics"]["rules"][0]["message"] = "demand trop forte, promo suspendue"
    data["privacy"].update({"aliases": {"promo": "lever_a", "demand": "kpi", "price": "lever_b"}})
    prepared = prepare(spec_from_dict(data, str(Path(retail_info["spec"]).parent)), DEMO_KEY, True)
    dyn = prepared.spec.dynamics
    assert {x.lever for x in dyn.levers} == {"lever_a", "lever_b"}
    assert dyn.rules[0].variable == "kpi" and dyn.rules[0].lock == ("lever_a",)
    assert dyn.rules[0].message == "kpi trop forte, lever_a suspendue"


def test_pipeline_server_and_one_step_questions(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    envs = make_envs(retail_twin, retail_prepared.panel, ExportConfig(horizon=6))
    assert all(isinstance(e, EventTwinEnv) for e in envs)
    plain = envs[0].plain()
    assert type(plain) is TwinEnv and plain.legal_actions(plain.reset(0)) == list(
        range(len(plain.action_table))
    )
    service = EnvService(envs, max_sessions=4)
    status, spec = service.handle("GET", "/spec", {})
    assert status == 200
    sid = service.handle("POST", "/reset", {"seed": 2})[1]["session"]
    status, out = service.handle(
        "POST", "/preview", {"session": sid, "action": '{"promo": 1}', "steps": 3}
    )
    assert status == 200 and out["previews_left"] == 2 and "projected_return" in out
    service.handle("POST", "/preview", {"session": sid, "action_index": 0})
    service.handle("POST", "/preview", {"session": sid, "action_index": 0})
    status, out = service.handle("POST", "/preview", {"session": sid, "action_index": 0})
    assert status == 400 and "look-ahead" in out["error"]
    status, step = service.handle("POST", "/step", {"session": sid, "action": '{"promo": 1}'})
    assert status == 200
    status, out = service.handle("POST", "/step", {"session": sid, "action": '{"promo": 0}'})
    assert status == 400 and "frozen" in out["error"]
    plain_service = EnvService([plain])
    sid = plain_service.handle("POST", "/reset", {})[1]["session"]
    assert plain_service.handle("POST", "/preview", {"session": sid, "action_index": 0})[0] == 404
