"""Systems layer: ERP, CRM, stock and ledger sharing the twin's state."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.demo import retail_ops
from causaltwin.dynamics import EventTwinEnv
from causaltwin.env import TwinEnv
from causaltwin.episodes import episode_set, report, run_references
from causaltwin.export import ExportConfig
from causaltwin.pipeline import Prepared, make_envs, prepare
from causaltwin.privacy import DEMO_KEY, mask_spec
from causaltwin.protocol import counterfactual_returns
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService
from causaltwin.spec import SpecError, load_spec, spec_from_dict
from causaltwin.systems import END_PERIOD, SystemsEnv, SystemsState, ToolSession, system_tools


@pytest.fixture(scope="module")
def ops_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail_ops(tmp_path_factory.mktemp("retail_ops"), seed=0)


@pytest.fixture(scope="module")
def ops_prepared(ops_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(ops_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="module")
def ops_twin(ops_prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(ops_prepared.spec, ops_prepared.panel, ops_prepared.experiments)


def _env(
    twin: CausalTwin, prepared: Prepared, horizon: int = 10, stock: Any = None, **kw: Any
) -> SystemsEnv:
    """The demo's systems; `stock` overrides fields of the inventory system."""
    other = copy.copy(twin)
    systems = tuple(
        replace(x, **(stock or {})) if x.type == "inventory" else x for x in twin.spec.systems
    )
    other.spec = replace(twin.spec, systems=systems)
    kw.setdefault("mode", "augmented")
    kw.setdefault("noise", "gaussian")
    return SystemsEnv(other, prepared.panel, horizon=horizon, **kw)


def _s(state: Any) -> SystemsState:
    assert isinstance(state, SystemsState)
    return state


def _act(env: SystemsEnv, state: Any, **levels: float) -> int:
    return env.action_index(levels, env.keep_levels(state))


def test_sales_capped_by_stock_and_ledger(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    env = _env(ops_twin, ops_prepared, stock={"initial": 10.0})
    s = _s(env.reset(3))
    t0 = s.t
    reward = env.step(s, env.default_action(s))
    flow = s.flows["stock"]
    demand = float(s.values["demand"][0, t0])  # the twin's demand is the market's, unchanged
    assert flow["demand"] == pytest.approx(max(demand, 0.0))
    assert flow["sales"] == pytest.approx(min(flow["demand"], 10.0))
    assert flow["lost"] == pytest.approx(flow["demand"] - flow["sales"]) and flow["lost"] > 0
    assert s.stock["stock"] == pytest.approx(10.0 - flow["sales"])
    entry = s.ledger[-1]
    assert entry["objective"] == pytest.approx(10.0 * flow["sales"])  # price 10 x sales
    assert entry["lost_objective"] == pytest.approx(10.0 * flow["lost"])
    assert entry["orders"] == 0 and entry["holding"] == pytest.approx(0.0)
    assert entry["net"] == pytest.approx(reward) and s.total == pytest.approx(reward)
    assert [e["kind"] for e in env.events(s)].count("stockout") == 1
    assert any("stock-out in stock" in m for m in env.observe(s)["events"])


def test_orders_arrive_after_lead_time_and_capacity(
    ops_prepared: Prepared, ops_twin: CausalTwin
) -> None:
    env = _env(ops_twin, ops_prepared, stock={"initial": 0.0, "capacity": 100.0})
    s = _s(env.reset(5))
    t0 = s.t
    reward = env.step(s, _act(env, s, commande=150))
    assert s.ledger[-1]["orders"] == pytest.approx(30.0 + 6.0 * 150)
    assert reward == pytest.approx(-930.0)  # nothing on hand: no sales, no holding
    assert s.transit == [(t0 + 2, "stock", 150.0)]
    env.step(s, env.default_action(s))
    assert s.stock["stock"] == pytest.approx(100.0)  # delivered at the start of t0 + 2
    kinds = {e["kind"]: e for e in env.events(s)}
    assert kinds["received"]["value"] == 100 and kinds["overflow"]["value"] == 50
    env.step(s, env.default_action(s))
    assert s.flows["stock"]["received"] == pytest.approx(100.0)
    assert s.stock["stock"] == pytest.approx(100.0 - s.flows["stock"]["sales"])
    view = env.system_view(s, env.by_name["stock"])
    assert view["on_hand"] == pytest.approx(s.stock["stock"], abs=1e-4)
    assert view["in_transit"] == [] and view["last_period"]["received"] == 100


def test_stockout_freezes_promotions(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    env = _env(ops_twin, ops_prepared, stock={"initial": 0.0, "lead_time": 0})
    s = _s(env.reset(1))
    t0 = s.t
    promo = env.action_index({"promo": 1, "price": 10, "commande": 0})
    assert promo in env.legal_actions(s)
    env.step(s, env.default_action(s))  # empty shelves: stock-out at t0
    assert promo not in env.legal_actions(s)
    assert "stock-out stock" in env.why_illegal(s, promo)
    with pytest.raises(ValueError, match="frozen"):
        env.step(s, promo)
    env.step(s, _act(env, s, commande=150))  # lead time 0: received at once, no stock-out
    assert s.flows["stock"]["lost"] == 0 and s.flows["stock"]["received"] == 150
    assert promo not in env.legal_actions(s)  # frozen two periods after the stock-out
    env.step(s, env.default_action(s))
    assert s.t == t0 + 3 and promo in env.legal_actions(s)
    assert env.system_view(s, env.by_name["crm"])["levers"]["promo"]["frozen_until"] is None


def test_order_is_a_momentary_operational_lever(
    ops_prepared: Prepared, ops_twin: CausalTwin
) -> None:
    env = _env(ops_twin, ops_prepared)
    assert env.causal_actions == ("promo", "price") and env.actions[-1] == "commande"
    assert len(env.action_table) == 40 and len(env.world_table) == 10
    s = _s(env.reset(2))
    env.step(s, _act(env, s, commande=50, price=12))
    keep = env.keep_levels(s)
    assert keep is not None and keep["commande"] == 0 and keep["price"] == 12
    assert env.action_table[env.default_action(s)]["commande"] == 0
    assert "commande[t-1]" not in env.observe(s) and "commande" not in s.values
    assert not [e for e in env.events(s) if e.get("name") == "commande"]
    assert "commande" in env.lever_description("commande") or "stock" in env.lever_description(
        "commande"
    )
    plain = env.plain()
    assert type(plain) is TwinEnv and plain.actions == ("promo", "price")
    assert len(plain.action_table) == 10


def test_deterministic_clones_and_look_ahead(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    env = _env(ops_twin, ops_prepared, horizon=6)
    a, b = _s(env.reset(7)), _s(env.reset(7))
    for levels in ({"commande": 100}, {"promo": 1}, {}):
        assert env.step(a, _act(env, a, **levels)) == env.step(b, _act(env, b, **levels))
    assert a.stock == b.stock and a.ledger == b.ledger and a.transit == b.transit
    c = _s(a.clone())
    assert c.stock == a.stock and c.ledger is not a.ledger and c.transit == a.transit
    order = _act(env, c, commande=150)
    assert env.step(c, order) == env.step(_s(a.clone()), order)  # clones share the future
    assert a.t == c.t - 1 and a.transit != c.transit  # and stay separate
    returns = counterfactual_returns(env, a, 2, env.default_action)
    assert set(returns) == set(env.legal_actions(a))
    out = env.preview(a, order, 2)
    assert "projected_return" in out and out["previews_left"] == 2


def test_truncated_windows_value_the_stock_left(
    ops_prepared: Prepared, ops_twin: CausalTwin
) -> None:
    env = _env(ops_twin, ops_prepared, horizon=6)
    s = _s(env.reset(8))
    assert env.terminal_value(s) == pytest.approx(6.0 * 100)
    keep, order = env.default_action(s), _act(env, s, commande=150)
    returns = counterfactual_returns(env, s, 1)
    # one period: the order costs 30 + 6 x 150 and leaves 150 units in transit worth 6 x 150
    assert returns[order] - returns[keep] == pytest.approx(-30.0)
    end = _s(s.clone())
    while not env.done(end):
        env.step(end, keep)
    assert env.terminal_value(end) == 0.0  # the salvage is already in the last reward
    assert end.ledger[-1]["salvage"] == pytest.approx(6.0 * end.stock["stock"])


def test_behaviour_replenishes_up_to_the_base_stock(
    ops_prepared: Prepared, ops_twin: CausalTwin
) -> None:
    env = _env(ops_twin, ops_prepared)
    s = _s(env.reset(4))
    base = env.base_stock["stock"]
    demand = np.asarray(ops_prepared.panel.values["demand"], dtype=float)
    assert base == pytest.approx(1.2 * 3 * float(np.nanmean(demand)))
    need = base - s.stock["stock"]
    pick = env.action_table[env.behaviour_action(s)]["commande"]
    assert pick == min([v for v in env.levels["commande"] if v >= need] or [150.0])
    s.transit.append((s.t + 1, "stock", 150.0))  # stock in transit counts in the position
    assert env.action_table[env.behaviour_action(s)]["commande"] == 0


def test_spec_round_trip_and_validation(ops_info: dict[str, Any]) -> None:
    path = Path(ops_info["spec"])
    spec = load_spec(path)
    assert [x.name for x in spec.systems] == ["erp", "crm", "stock", "finance"]
    again = spec_from_dict(json.loads(json.dumps(spec.to_dict())), str(path.parent))
    assert again.systems == spec.systems
    data: dict[str, Any] = json.loads(path.read_text())

    def broken(index: int, **change: Any) -> None:
        d = copy.deepcopy(data)
        d["systems"][index].update(change)
        with pytest.raises(SpecError):
            spec_from_dict(d, str(path.parent))

    broken(0, levers=["price", "promo"])  # promo already belongs to the CRM
    broken(0, levers=["demand"])  # not an action
    broken(2, order="price")  # the order lever must be a new name
    broken(2, order_levels=[50, 100])  # no "no order" level
    broken(2, consumes="promo")  # an action, not an outcome
    broken(2, capacity=50)  # below the initial stock
    broken(2, unit_cost=-1)
    broken(2, stockout_lock=["demand"])
    broken(1, type="crm")
    untimed = copy.deepcopy(data)
    untimed.pop("time")
    untimed.pop("freq")
    untimed.pop("dynamics")
    with pytest.raises(SpecError, match="time column"):
        spec_from_dict(untimed, str(path.parent))


def test_masking_and_aliases_cover_systems(ops_info: dict[str, Any]) -> None:
    path = Path(ops_info["spec"])
    base = load_spec(path)
    masked, factor = mask_spec(base, {"demand": 2.0})
    stock = masked.systems[2]
    assert stock.initial == pytest.approx(200.0) and stock.capacity == pytest.approx(600.0)
    assert stock.order_levels == (0.0, 100.0, 200.0, 300.0)
    assert stock.unit_cost == pytest.approx(6.0 * factor / 2.0)
    assert stock.order_cost == pytest.approx(30.0 * factor)
    assert stock.holding_cost == pytest.approx(0.2 * factor / 2.0)
    data: dict[str, Any] = json.loads(path.read_text())
    data["systems"][2]["stockout_message"] = "demand perdue, promo suspendue"
    data["privacy"].update({"aliases": {"promo": "lever_a", "demand": "kpi", "price": "lever_b"}})
    prepared = prepare(spec_from_dict(data, str(path.parent)), DEMO_KEY, True)
    erp, crm, stock, _ = prepared.spec.systems
    assert erp.levers == ("lever_b",) and crm.levers == ("lever_a",)
    assert stock.consumes == "kpi" and stock.stockout_lock == ("lever_a",)
    assert stock.stockout_message == "kpi perdue, lever_a suspendue"


def test_tool_session(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    env = _env(ops_twin, ops_prepared, stock={"initial": 0.0}, lang="fr")
    names = [t["function"]["name"] for t in system_tools(env)]
    assert names == [
        "erp_view",
        "erp_set",
        "crm_view",
        "crm_set",
        "stock_view",
        "stock_order",
        "finance_view",
        END_PERIOD,
    ]
    s = _s(env.reset(6))
    session = ToolSession(env, s)
    assert session.call("stock_view")["on_hand"] == 0
    assert session.call("finance_view")["last_period"] is None
    assert session.call("erp_set", {"price": 12})["staged"] == {"price": 12.0}
    with pytest.raises(ValueError, match="does not own"):
        session.call("crm_set", {"price": 9})
    with pytest.raises(ValueError, match="not one of"):
        session.call("erp_set", {"price": 13})
    with pytest.raises(ValueError, match="no tool"):
        session.call("finance_set", {})
    with pytest.raises(ValueError, match="unknown tool"):
        session.call("hr_view")
    session.call("stock_order", {"quantity": 100})
    out = session.call(END_PERIOD)
    assert out["action"] == '{"promo": 0, "price": 12, "commande": 100}'
    assert not session.staged and out["done"] is False
    assert "Systèmes" in out["text"] and "rupture de stock" in out["text"]
    assert any("rupture de stock dans stock" in m for m in out["events"])
    with pytest.raises(ValueError, match="gelé"):
        session.call("crm_set", {"promo": 1})  # the stock-out froze the CRM
    ledger = session.call("finance_view")["last_period"]
    assert ledger["orders"] == pytest.approx(630.0)
    while not env.done(s):
        session.call(END_PERIOD)
    with pytest.raises(RuntimeError):
        session.call(END_PERIOD)
    assert "commande omise" in env.objective_text()


def test_server_tool_route(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    envs = make_envs(ops_twin, ops_prepared.panel, ExportConfig(horizon=5))
    assert all(isinstance(e, SystemsEnv) for e in envs)
    service = EnvService(envs, max_sessions=4)
    status, spec = service.handle("GET", "/spec", {})
    assert status == 200 and spec["system_tools"][-1]["function"]["name"] == END_PERIOD
    sid = service.handle("POST", "/reset", {"seed": 3})[1]["session"]
    status, out = service.handle("POST", "/tool", {"session": sid, "name": "stock_view"})
    assert status == 200 and out["type"] == "inventory"
    tool = {"session": sid, "name": "stock_order", "arguments": {"quantity": 50}}
    assert service.handle("POST", "/tool", tool)[1]["staged"] == {"commande": 50.0}
    assert service.sessions[sid].staged == {"commande": 50.0}
    status, out = service.handle("POST", "/tool", {"session": sid, "name": END_PERIOD})
    assert status == 200 and '"commande": 50' in out["action"] and "total" in out
    service.handle("POST", "/tool", tool)
    service.handle("POST", "/step", {"session": sid, "action_index": 0})
    assert service.sessions[sid].staged == {}  # a plain step drops what was staged
    bad = service.handle("POST", "/tool", {"session": sid, "name": "erp_set", "arguments": []})
    assert bad[0] == 400
    assert service.handle("POST", "/tool", {"session": sid, "name": "nope"})[0] == 400
    assert service.handle("POST", "/close", {"session": sid})[0] == 200
    assert service.handle("POST", "/tool", {"session": sid, "name": "stock_view"})[0] == 404
    plain = EventTwinEnv(ops_twin, ops_prepared.panel, horizon=4, mode="augmented")
    other = EnvService([plain])
    sid = other.handle("POST", "/reset", {})[1]["session"]
    assert other.handle("POST", "/tool", {"session": sid, "name": "stock_view"})[0] == 404


def test_episode_references_on_systems(ops_prepared: Prepared, ops_twin: CausalTwin) -> None:
    env = _env(ops_twin, ops_prepared, horizon=8)
    episodes = episode_set([env.scenario_name], 3, seed=1)
    refs = run_references(
        episodes, {env.scenario_name: env}, horizon=3, samples=2, regret_horizon=3
    )
    rows = report(episodes, refs)["policies"]
    assert rows["oracle"]["regret_per_decision"]["mean"] == pytest.approx(0.0, abs=1e-9)
    # a window covering the lead time + 1 sees what an order buys: the planners restock
    assert rows["oracle"]["return"]["mean"] > rows["keep"]["return"]["mean"]
    orders = [st["action"] for r in refs["oracle"].values() for st in r["steps"]]
    assert any('"commande": 0}' not in a for a in orders)
    assert {"behaviour", "forecast", "random"} <= set(rows)
    assert all(np.isfinite(r["return"]["mean"]) for r in rows.values())
    stockouts = rows["keep"]["events_per_episode"].get("stockout", 0.0)
    assert rows["keep"]["consequences_per_episode"] >= stockouts


def test_french_templates_avoid_the_demo_region_names(
    ops_prepared: Prepared, ops_twin: CausalTwin
) -> None:
    """The privacy audit fails closed on raw category values in any output; the demo regions
    include « est », a common French word, so templates must not use it."""
    import re

    from causaltwin import dynamics, episodes, multiagent, systems

    env = _env(ops_twin, ops_prepared, lang="fr")
    texts = [env.objective_text()]
    for module in (dynamics, episodes, systems, multiagent):
        for text in module.WORDS["fr"].values():
            texts.extend(text.values() if isinstance(text, dict) else [text])
    regions = re.compile(r"\b(nord|sud|est|ouest)\b", re.IGNORECASE)
    assert not [t for t in texts if regions.search(t)]
