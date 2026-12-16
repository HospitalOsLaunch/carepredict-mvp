"""Invariants and milestones evaluated on the event log: penalties in the reward, look-ahead
requirements, fatal invariants, milestone chains and deadlines, clones, partial views,
grades, reports, server, privacy and the exported grader."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.checks import GRADER_SOURCE, grade, load_grader, render_checks, rules
from causaltwin.demo import retail_checks, retail_team
from causaltwin.episodes import REFERENCES, episode_set, render_report, report, run_references
from causaltwin.multiagent import REFERENCES as MULTI_REFERENCES
from causaltwin.multiagent import MultiAgentEnv
from causaltwin.multiagent import render_report as render_multi_report
from causaltwin.multiagent import report as multi_report
from causaltwin.multiagent import run_references as multi_references
from causaltwin.pipeline import Prepared, prepare
from causaltwin.privacy import DEMO_KEY, mask_spec, rename_spec
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService
from causaltwin.spec import (
    Alias,
    Checks,
    Condition,
    EventPattern,
    Invariant,
    Milestone,
    SpecError,
    TwinSpec,
    load_spec,
    spec_from_dict,
)
from causaltwin.systems import SystemsEnv, SystemsState


@pytest.fixture(scope="module")
def checks_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail_checks(tmp_path_factory.mktemp("retail_checks"), seed=0)


@pytest.fixture(scope="module")
def prepared(checks_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(checks_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="module")
def twin(prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(prepared.spec, prepared.panel, prepared.experiments)


def _with(twin: CausalTwin, checks: Checks) -> CausalTwin:
    out = copy.copy(twin)
    out.spec = replace(twin.spec, checks=checks)
    return out


def _env(
    twin: CausalTwin,
    prepared: Prepared,
    checks: Checks | None = None,
    horizon: int = 10,
    **kw: Any,
) -> SystemsEnv:
    if checks is not None:
        twin = _with(twin, checks)
    kw.setdefault("mode", "augmented")
    kw.setdefault("noise", "gaussian")
    kw.setdefault("lang", "fr")
    return SystemsEnv(twin, prepared.panel, horizon=horizon, **kw)


def _act(env: SystemsEnv, state: SystemsState, **levels: float) -> int:
    combo = dict(env.action_table[env.default_action(state)])
    combo.update(levels)
    return env.action_index(combo)


def _play(env: SystemsEnv, state: SystemsState, plan: dict[int, dict[str, float]]) -> None:
    """Period k (1-based) -> levels to set; otherwise change nothing."""
    k = 1
    while not env.done(state):
        env.step(state, _act(env, state, **plan.get(k, {})))
        k += 1


def _summary(env: SystemsEnv, state: SystemsState) -> dict[str, Any]:
    out = env.check_summary(state)
    assert out is not None
    return out


# -- spec ----------------------------------------------------------------------------------------
def test_spec_round_trip_and_validation(checks_info: dict[str, Any]) -> None:
    path = Path(checks_info["spec"])
    spec = load_spec(path)
    c = spec.checks
    assert [x.name for x in c.invariants][:2] == ["jamais_de_rupture", "stock_plafond"]
    assert c.invariants[0].event == EventPattern("stockout", "stock")
    assert c.invariants[2].requires == EventPattern("preview")
    assert c.milestones[1].event == EventPattern("received", "stock", above=0.0)
    again = spec_from_dict(spec.to_dict(), str(path.parent))
    assert again.checks == c
    assert "checks" not in replace(spec, checks=Checks()).to_dict()

    def problems(edit: Any) -> str:
        data: dict[str, Any] = json.loads(path.read_text())
        edit(data)
        with pytest.raises(SpecError) as info:
            spec_from_dict(data, str(path.parent))
        return str(info.value)

    def add(**x: Any) -> Any:
        return lambda d: d["checks"]["invariants"].append({"name": "x", **x})

    def milestone(i: int, **x: Any) -> Any:
        return lambda d: d["checks"]["milestones"][i].update(x)

    assert "unknown event kind" in problems(add(event="explosion"))
    assert "leave the name empty" in problems(add(event="preview:promo"))
    assert "cannot appear" in problems(add(event="stockout:promo"))
    assert "exactly one" in problems(add())
    assert "apply to an event" in problems(
        add(condition={"variable": "stock", "threshold": 1}, max=1)
    )
    assert "needs a name" in problems(add(event={"kind": "decided", "above": 1}))
    assert "not observed" in problems(add(condition={"variable": "shock", "threshold": 1}))
    assert ">= 0" in problems(add(event="stockout", penalty=-1))
    assert "listed before" in problems(milestone(0, after="reassort_regulier"))
    assert "from 1" in problems(milestone(0, by=0))
    assert "credit must be positive" in problems(milestone(0, credit=0))
    assert "unique" in problems(milestone(0, name="jamais_de_rupture"))
    assert "time column" in problems(lambda d: d.update(time=""))


# -- evaluation ----------------------------------------------------------------------------------
def test_penalties_enter_the_reward_exactly(prepared: Prepared, twin: CausalTwin) -> None:
    env, bare = _env(twin, prepared), _env(twin, prepared, Checks())
    s, b = env.reset(5), bare.reset(5)
    assert bare.check_summary(b) is None and b.checks is None
    gaps = []
    while not env.done(s):
        gaps.append(bare.step(b, bare.default_action(b)) - env.step(s, env.default_action(s)))
    out = _summary(env, s)
    stockouts = sum(e["kind"] == "stockout" for e in s.log)
    assert stockouts > 0 and out["violations"]["jamais_de_rupture"] == stockouts
    assert out["penalty"] == pytest.approx(
        100.0 * stockouts + 40.0 * out["violations"]["stock_plafond"]
    )
    assert sum(gaps) == pytest.approx(out["penalty"])  # charged in the periods they happen
    assert s.total == pytest.approx(b.total - out["penalty"])
    assert out["graded_return"] == out["return"] == s.total
    assert [e["kind"] for e in s.log].count("violation") == sum(out["violations"].values())
    off = _env(twin, prepared, replace(env.checks, in_reward=False))
    o = off.reset(5)
    while not off.done(o):
        off.step(o, off.default_action(o))
    out_off = _summary(off, o)
    assert o.total == pytest.approx(b.total)
    assert out_off["graded_return"] == pytest.approx(b.total - out_off["penalty"])
    assert out_off["penalty"] == pytest.approx(out["penalty"])


def test_a_request_needs_a_look_ahead_the_same_period(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared, horizon=4)
    s = env.reset(2)
    promo = _act(env, s, promo=1)
    env.step(s, promo)
    assert _summary(env, s)["violations"]["promo_anticipee"] == 1
    assert any("invariant promo_anticipee enfreint (pénalité 30)" in m for m in env.inbox(s))
    s = env.reset(2)
    env.preview(s, promo, steps=2, samples=2)
    env.step(s, promo)
    assert _summary(env, s)["violations"]["promo_anticipee"] == 0
    s = env.reset(2)  # a look-ahead of an earlier period does not count (within 0)
    env.preview(s, promo, steps=2, samples=2)
    env.step(s, env.default_action(s))
    env.step(s, promo)
    assert _summary(env, s)["violations"]["promo_anticipee"] == 1
    loose = replace(
        env.checks,
        invariants=tuple(
            replace(x, within=1) if x.name == "promo_anticipee" else x
            for x in env.checks.invariants
        ),
    )
    env = _env(twin, prepared, loose, horizon=4)
    s = env.reset(2)
    env.preview(s, promo, steps=2, samples=2)
    env.step(s, env.default_action(s))
    env.step(s, promo)
    assert _summary(env, s)["violations"]["promo_anticipee"] == 0


def test_milestones_follow_their_chain_and_deadlines(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared)
    s = env.reset(4)
    _play(env, s, {})
    out = _summary(env, s)
    assert out["milestones"] == dict.fromkeys(out["milestones"])
    assert out["missed"] == ["commande_passee", "livraison_recue", "reassort_regulier"]
    start = s.stop - env.horizon
    missed = {e["name"]: e["t"] - start + 1 for e in s.log if e["kind"] == "missed"}
    assert missed == {"commande_passee": 4, "livraison_recue": 6, "reassort_regulier": 8}
    assert out["milestone_score"] == 0.0
    s = env.reset(4)
    _play(env, s, {1: {"commande": 50}, 2: {"commande": 50}})  # both before the delivery
    out = _summary(env, s)
    assert out["milestones"] == {
        "commande_passee": 1,
        "livraison_recue": 3,
        "reassort_regulier": None,
    }
    assert out["milestone_score"] == pytest.approx(0.5)
    s = env.reset(4)
    _play(env, s, {2: {"commande": 50}, 4: {"commande": 50}})
    out = _summary(env, s)
    assert out["milestones"] == {"commande_passee": 2, "livraison_recue": 4, "reassort_regulier": 4}
    assert out["milestone_score"] == 1.0 and out["missed"] == []
    s = env.reset(4)
    _play(env, s, {5: {"commande": 50}})  # too late for the first step: the chain is lost
    assert _summary(env, s)["milestones"] == dict.fromkeys(out["milestones"])
    texts = []
    s = env.reset(4)
    while not env.done(s):
        env.step(
            s, _act(env, s, commande=50) if s.t == s.stop - env.horizon else env.default_action(s)
        )
        texts += env.inbox(s)
    assert any(t.startswith("jalon commande_passee atteint (période ") for t in texts)


def test_conditions_and_fatal_invariants(prepared: Prepared, twin: CausalTwin) -> None:
    checks = Checks(
        invariants=(
            Invariant("plafond", condition=Condition("stock", 60.0), penalty=1.0),
            Invariant(
                "petites_commandes", event=EventPattern("ordered", "stock", above=60.0), fatal=True
            ),
            Invariant("deux_commandes", event=EventPattern("ordered", "stock"), max=2, penalty=5.0),
        ),
        milestones=(Milestone("haut", condition=Condition("stock", 120.0)),),
    )
    env = _env(twin, prepared, checks, horizon=8)
    s = env.reset(1)
    on_hand = []
    while not env.done(s):
        env.step(s, _act(env, s, commande=50))
        on_hand.append(s.flows["stock"]["on_hand"])
    out = _summary(env, s)
    assert out["violations"]["plafond"] == sum(x > 60 for x in on_hand)
    assert out["violations"]["deux_commandes"] == 8 - 2
    assert out["violations"]["petites_commandes"] == 0 and not out["failed"]
    reached = next((k for k, x in enumerate(on_hand, 1) if x > 120), None)
    assert out["milestones"]["haut"] == reached
    s = env.reset(1)
    env.step(s, _act(env, s, commande=100))
    assert any(m.endswith("; l'épisode échoue") for m in env.inbox(s))
    while not env.done(s):
        env.step(s, env.default_action(s))
    out = _summary(env, s)
    assert out["failed"] and out["failed_by"] == "petites_commandes"
    assert grade(out, keep=0.0, oracle=1e6, checks=checks) == 0.0


def test_clones_carry_their_own_progress(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared)
    s = env.reset(6)
    _act_order = _act(env, s, commande=50)
    env.step(s, _act_order)
    env.step(s, env.default_action(s))
    c = s.clone()
    assert c.checks is not None and s.checks is not None and c.checks is not s.checks
    c.checks.reached["x"] = 1
    assert "x" not in s.checks.reached
    del c.checks.reached["x"]
    for state in (s, c):
        while not env.done(state):
            env.step(state, env.default_action(state))
    assert _summary(env, s) == _summary(env, c)


def test_what_the_agent_sees(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared)
    s = env.reset(3)
    text = env.render(s)
    assert "Règles notées (invariants et jalons):" in text
    assert "jamais : rupture de stock dans stock; pénalité 100 par infraction" in text
    assert "demande d'accord pour promo sans simulation d'anticipation plus tôt" in text
    assert "une infraction fait échouer l'épisode" in text
    assert "jalon livraison_recue: premier réassort livré; livraison dans stock > 0" in text
    assert text.rstrip().endswith("moins les pénalités des invariants enfreints")
    assert "pénalités des invariants enfreints sont déduites" in env.objective_text()
    obs = env.observe(s)["checks"]
    assert obs["milestones"]["commande_passee"]["status"] == "pending"
    assert env.info()["checks"]["invariants"][0] == "jamais_de_rupture"
    hidden = _env(twin, prepared, replace(env.checks, show=False))
    h = hidden.reset(3)
    assert "Règles notées" not in hidden.render(h) and "checks" not in hidden.observe(h)
    assert "pénalités" not in hidden.objective_text()
    assert hidden.info()["checks"]["invariants"] == 4
    seen = []
    while not hidden.done(h):
        hidden.step(h, hidden.default_action(h))
        seen += hidden.inbox(h)
    assert not any("invariant" in m or "jalon" in m for m in seen)
    assert _summary(hidden, h)["penalty"] > 0  # still charged


def test_each_agent_sees_the_checks_about_what_it_sees(
    tmp_path: Path, prepared: Prepared, twin: CausalTwin
) -> None:
    info = retail_team(tmp_path, seed=0)
    team_prepared = prepare(load_spec(Path(info["spec"])), DEMO_KEY, demo_key=True)
    team = CausalTwin.fit(team_prepared.spec, team_prepared.panel, team_prepared.experiments)
    env = SystemsEnv(
        _with(team, twin.spec.checks), team_prepared.panel, horizon=8, mode="augmented",
        noise="gaussian", lang="fr",
    )  # fmt: skip
    menv = MultiAgentEnv(env)
    state = menv.reset(5)
    shop, buyer = menv.render(state, "commercial"), menv.render(state, "approvisionnement")
    assert "promo_anticipee" in shop and "jamais_de_rupture" not in shop
    assert "jamais_de_rupture" in buyer and "promo_anticipee" not in buyer
    heard: dict[str, list[str]] = {"commercial": [], "approvisionnement": []}
    while not menv.done(state):
        menv.step(state, {})
        if not menv.done(state):
            for n in heard:
                heard[n] += menv.observe(state, n)["events"]
    assert any("jamais_de_rupture enfreint" in m for m in heard["approvisionnement"])
    assert not any("jamais_de_rupture" in m for m in heard["commercial"])
    eps = episode_set(["historical"], 2)
    # a planning horizon beyond the lead time: a shorter one never sees an order pay
    refs = multi_references(eps, {"historical": menv}, ("keep", "oracle"), 4, 2, 2)
    assert all("checks" in r for recs in refs.values() for r in recs.values())
    rep = multi_report(eps, refs, list(menv.order), checks=env.checks)
    rows = rep["checks"]["policies"]
    assert rows["keep"]["grade"]["mean"] == pytest.approx(0.0)  # no order: no milestone
    assert rows["oracle"]["grade"]["mean"] > 0.5
    assert "## Invariants et jalons" in render_multi_report(rep)
    assert set(MULTI_REFERENCES) >= {"keep", "oracle"}


# -- grades and reports -------------------------------------------------------------------------
def test_grades_follow_the_grader_source(prepared: Prepared, twin: CausalTwin) -> None:
    checks = twin.spec.checks
    summary = {
        "return": 150.0,
        "graded_return": 150.0,
        "violations": {"jamais_de_rupture": 1},
        "milestones": {"commande_passee": 2, "livraison_recue": None, "reassort_regulier": None},
        "failed": False,
        "milestone_score": 0.25,
        "penalty": 100.0,
    }
    # return score (150 - 100) / (300 - 100) = 0.25; milestone score 1 / 4
    assert grade(summary, 100.0, 300.0, checks) == pytest.approx(0.25)
    assert grade(summary, 100.0, 50.0, checks) == pytest.approx((1.0 + 0.25) / 2)
    assert grade(summary, 200.0, 300.0, replace(checks, milestone_weight=0.0)) == 0.0
    off = replace(checks, in_reward=False)
    # without penalties in the reward the grader deducts them: 150 - 100 = 50 < keep
    assert grade(summary, 40.0, 60.0, off) == pytest.approx((0.5 + 0.25) / 2)
    fatal = {**summary, "violations": {"pas_de_debordement": 1}}
    assert grade(fatal, 0.0, 1.0, checks) == 0.0
    task = {
        "checks": rules(Checks(invariants=checks.invariants)),
        "references": {"keep": 0, "oracle": 10},
    }
    parts = load_grader()["episode_parts"]({"return": 5.0, "violations": {}}, task)
    assert parts["milestone_score"] is None and parts["grade"] == pytest.approx(0.5)


def test_episode_report_grades_every_policy(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared, horizon=6)
    eps = episode_set(["historical"], 3)
    refs = run_references(eps, {"historical": env}, REFERENCES, 2, 2, 2)
    rep = report(eps, refs, checks=env.checks)
    rows = rep["checks"]["policies"]
    assert set(rows) == set(REFERENCES)
    keep = rows["keep"]
    assert (
        keep["grade"]["mean"] == pytest.approx(0.0) and keep["violations"]["jamais_de_rupture"] > 0
    )
    assert keep["milestones"]["commande_passee"] == 0.0
    oracle = rows["oracle"]
    expected = (1.0 + oracle["milestone_score"]["mean"]) / 2
    assert oracle["grade"]["mean"] == pytest.approx(expected)
    assert oracle["graded_return"]["mean"] > keep["graded_return"]["mean"]
    text = render_report(rep)
    assert "## Invariants et jalons" in text and "pas_de_debordement (éliminatoire)" in text
    assert "reassort_regulier (période 8)" in text
    assert render_checks({"keep": None}, {}, rules(env.checks)) == []
    assert "checks" not in report(eps, refs)


def test_server_returns_the_grader_input(prepared: Prepared, twin: CausalTwin) -> None:
    env = _env(twin, prepared, horizon=3)
    service = EnvService([env])
    sid = service.handle("POST", "/reset", {"seed": 4})[1]["session"]
    body: dict[str, Any] = {}
    for _ in range(3):
        status, body = service.handle("POST", "/step", {"session": sid, "action": "{}"})
        assert status == 200
        assert ("checks" in body) == body["done"]
    assert body["checks"]["violations"]["jamais_de_rupture"] >= 0
    assert "observation" in body and body["observation"] is None
    status, closed = service.handle("POST", "/close", {"session": sid})
    assert closed["checks"] == body["checks"]


# -- privacy, export and the standalone grader ---------------------------------------------------
def test_privacy_masks_thresholds_and_renames_patterns(checks_info: dict[str, Any]) -> None:
    path = Path(checks_info["spec"])
    data: dict[str, Any] = json.loads(path.read_text())
    data["checks"]["invariants"].append(
        {"name": "grosse_commande", "event": {"kind": "ordered", "name": "stock", "above": 60}}
    )
    spec = spec_from_dict(data, str(path.parent))
    masked, k = mask_spec(spec, {"demand": 2.0})
    assert k == 1.0
    inv = {x.name: x for x in masked.checks.invariants}
    assert inv["stock_plafond"].condition == Condition("stock", 240.0)
    assert inv["grosse_commande"].event == EventPattern("ordered", "stock", above=120.0)
    assert inv["jamais_de_rupture"].penalty == 100.0
    aliased: TwinSpec = replace(
        spec, privacy=replace(spec.privacy, aliases=(Alias("promo", "lever_p"),))
    )
    public = rename_spec(aliased)
    inv = {x.name: x for x in public.checks.invariants}
    assert inv["promo_anticipee"].event == EventPattern("requested", "lever_p")
    assert inv["promo_anticipee"].requires == EventPattern("preview")


def test_cli_exports_tasks_and_a_standalone_grader(
    checks_info: dict[str, Any], tmp_path: Path
) -> None:
    from causaltwin.__main__ import main

    work = tmp_path / "demo"
    small = ["--qa", "1", "--hints", "2", "--preferences", "1", "--trajectories", "1"]
    small += ["--virtual-experiments", "1", "--transitions", "1", "--episodes", "1"]
    main(["demo", "--domain", "retail_checks", "--workdir", str(work), *small])
    export = work / "export"
    tasks = [json.loads(x) for x in (export / "episode_tasks.jsonl").read_text().splitlines()]
    assert tasks and all(t["checks"]["invariants"][0]["name"] == "jamais_de_rupture" for t in tasks)
    manifest = json.loads((export / "manifest.json").read_text())
    assert "episode_grader.py" in manifest["files"]
    assert manifest["counts"]["episode_tasks.jsonl"] == len(tasks)
    task = tasks[0]
    result = task["reference_checks"]["oracle"]
    script = tmp_path / "run_grader.py"
    script.write_text(
        "import json, runpy, sys\n"
        "g = runpy.run_path(sys.argv[1])\n"
        "task, result = json.load(open(sys.argv[2])), json.load(open(sys.argv[3]))\n"
        "print(json.dumps(g['episode_parts'](result, task)))\n"
    )
    (tmp_path / "task.json").write_text(json.dumps(task))
    (tmp_path / "result.json").write_text(json.dumps(result))
    done = subprocess.run(
        [sys.executable, "-I", str(script), str(export / "episode_grader.py"),
         str(tmp_path / "task.json"), str(tmp_path / "result.json")],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    parts = json.loads(done.stdout)
    assert parts["return_score"] == pytest.approx(1.0) and not parts["failed"]
    assert parts["grade"] == pytest.approx((1.0 + parts["milestone_score"]) / 2)
    keep = load_grader()["grade_episode"](task["reference_checks"]["keep"], task)
    assert keep == pytest.approx(0.0)
    assert GRADER_SOURCE.strip() in (export / "episode_grader.py").read_text()
    out = tmp_path / "episodes"
    common = ["--spec", str(checks_info["spec"]), "--workdir", str(work), "--demo-key"]
    main(
        [
            "episodes", *common, "--out", str(out), "--model", "none", "--n-episodes", "2",
            "--length", "3", "--samples", "2", "--regret-horizon", "2", "--plan-horizon", "2",
        ]
    )  # fmt: skip
    assert "## Invariants et jalons" in (out / "report.md").read_text()
    assert np.isfinite(
        json.loads((out / "report.json").read_text())["checks"]["policies"]["oracle"]["grade"][
            "mean"
        ]
    )
