"""Bench v4, the four pillars together: the frozen plan against the preregistration, profiles,
the two tracks on the same episodes, grades from the exported grader, gates, statistics,
deviations, the model guard, an end-to-end run with a scripted model and the command line."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.bench import (
    CONFIRMATORY_ARMS,
    FROZEN,
    PROFILES,
    Cluster,
    Setup,
    apply_profile,
    checks_section,
    cluster_test,
    deviations,
    episode_measures,
    fidelity,
    gates,
    holm,
    model_guard,
    run_bench,
    run_references,
    setup_cluster,
    student_p_value,
    student_quantile,
)
from causaltwin.checks import GRADER_SOURCE
from causaltwin.demo import retail_team
from causaltwin.dynamics import EventTwinEnv
from causaltwin.evaluate import Completion

ROOT = Path(__file__).resolve().parents[2]
PLAN = replace(FROZEN, episodes=1, length=8)
CLEAN = {"commit": "0123abc", "dirty": False}


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("bench") / "B0"


@pytest.fixture(scope="module")
def setup(folder: Path) -> Setup:
    return setup_cluster(Cluster("B", 0), PLAN, folder)


@pytest.fixture(scope="module")
def refs(setup: Setup, folder: Path) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    return run_references(setup, PLAN, folder)


def test_the_frozen_plan_is_the_preregistered_one() -> None:
    clusters = FROZEN.clusters()
    assert len(clusters) == 15 and len({c.seed for c in clusters}) == 15
    assert not {c.seed for c in clusters} & set(FROZEN.dev_seeds)
    assert clusters[0].id == "A11" and clusters[0].episode_seed == 40_011
    text = (ROOT / "docs/causaltwin/PREREGISTRATION_BANC_V4.md").read_text(encoding="utf-8")
    for written in ("11, 12, 13, 14, 15", "21, 22, 23, 24, 25", "31, 32, 33, 34, 35", "40 000"):
        assert written in text
    a, b = checks_section(FROZEN, PROFILES["A"]), checks_section(FROZEN, PROFILES["B"])
    assert [m["by"] for m in a["milestones"]] == [4, 6, 8]
    assert [m["by"] for m in b["milestones"]] == [4, 7, 9]
    assert [m.get("credit", 1) for m in b["milestones"]] == [1, 1, 2]
    fatal = [x for x in b["invariants"] if x.get("fatal")]
    assert [(x["name"], x["penalty"]) for x in fatal] == [("pas_de_debordement", 200.0)]
    assert b["weights"] == {"return": 3.0, "milestones": 1.0} and b["in_reward"]
    assert FROZEN.effort == "high" and FROZEN.fallbacks is None and FROZEN.retries == 1


def test_profiles_change_only_their_values(tmp_path: Path) -> None:
    info = retail_team(tmp_path / "data", seed=0, stores=12, days=60)
    spec = json.loads(Path(info["spec"]).read_text())
    base = copy.deepcopy(spec)
    apply_profile(spec, PROFILES["A"])
    assert spec == base  # profile A is the retail_team demo itself
    apply_profile(spec, PROFILES["C"])
    actors = {x["name"]: x for x in spec["governance"]["actors"]}
    assert actors["direction_regionale"]["quota"] == 1
    assert actors["direction_regionale"]["approve_rate"] == 0.6
    assert actors["controle_gestion"]["refuse_if"][0]["threshold"] == 60
    promo = next(x for x in spec["governance"]["approvals"] if x["lever"] == "promo")
    assert promo["delay"] == 2
    assert spec["systems"] == base["systems"]  # C leaves the stock alone
    apply_profile(spec, PROFILES["B"])
    stock = next(x for x in spec["systems"] if x["name"] == "stock")
    assert (stock["lead_time"], stock["capacity"], stock["initial"]) == (3, 200, 60)


def test_two_tracks_play_the_same_episodes(setup: Setup, refs: dict[str, Any]) -> None:
    assert setup.fidelity["passes"]
    episode = setup.episodes[0]
    solo, team = setup.solo[episode.scenario], setup.team[episode.scenario]
    assert not solo.spec.multiagent.active and team.env.spec.multiagent.active
    assert isinstance(solo, EventTwinEnv) and solo.role is not None
    assert set(solo.role.levers) == {"price", "promo", "commande"}
    a, b = solo.reset(episode.seed), team.reset(episode.seed).inner
    assert (a.entity, a.origin, a.t, a.stop) == (b.entity, b.origin, b.t, b.stop)
    for name in ("temperature", "week_end"):
        np.testing.assert_array_equal(a.values[name], b.values[name])
    for policy in ("keep", "behaviour"):
        s, e = refs["S"][policy][episode.id], refs["E"][policy][episode.id]
        assert s["return"] == pytest.approx(e["return"])
    # a central planner of the team is the solo planner: same branches, same choices
    assert refs["S"]["forecast"][episode.id]["return"] == pytest.approx(
        refs["E"]["forecast_team"][episode.id]["return"]
    )


def test_episode_grade_is_the_exported_grader(setup: Setup, refs: dict[str, Any]) -> None:
    namespace: dict[str, Any] = {}
    exec(compile(GRADER_SOURCE, "episode_grader", "exec"), namespace)  # noqa: S102
    i = setup.episodes[0].id
    for track in ("S", "E"):
        r = refs[track]
        low, high = (
            r["keep"][i]["checks"]["graded_return"],
            r["oracle"][i]["checks"]["graded_return"],
        )
        task = {"checks": setup.rules, "references": {"keep": low, "oracle": high}}
        for policy in r:
            m = episode_measures(r[policy][i], r["keep"][i], r["oracle"][i], setup.rules, track)
            assert m["grade"] == pytest.approx(
                namespace["grade_episode"](r[policy][i]["checks"], task)
            )
        keep = episode_measures(r["keep"][i], r["keep"][i], r["oracle"][i], setup.rules, track)
        oracle = episode_measures(r["oracle"][i], r["keep"][i], r["oracle"][i], setup.rules, track)
        assert keep["grade"] == 0.0 and oracle["normalized"] == pytest.approx(1.0)
    team = episode_measures(r["behaviour"][i], r["keep"][i], r["oracle"][i], setup.rules, "E")
    assert set(team["returns"]) == {"commercial", "approvisionnement"}


def test_fidelity_gate() -> None:
    def report(promo: float) -> dict[str, Any]:
        return {
            "identification": [
                {"edge": "promo -> demand", "estimate": promo, "se": 0.5},
                {"edge": "price -> demand", "estimate": -2.45, "se": 0.1},
            ]
        }

    truth = {"promo": 8.0, "price": -2.5}
    ok = fidelity(report(8.5), truth, FROZEN)
    assert ok["passes"] and ok["edges"][0]["z"] == pytest.approx(1.0)
    assert not fidelity(report(8.0 + 3.5 * 0.5), truth, FROZEN)["passes"]
    assert not fidelity(report(8.5), {"promo": 9.0, "price": -2.5}, FROZEN)["passes"]
    assert not fidelity({"identification": []}, truth, FROZEN)["passes"]


def test_student_intervals_and_holm() -> None:
    assert student_quantile(0.975, 14) == pytest.approx(2.1448, abs=1e-3)
    assert student_quantile(0.975, 1) == pytest.approx(12.706, abs=1e-2)
    assert student_p_value(2.1448, 14) == pytest.approx(0.05, abs=1e-3)
    t = cluster_test([0.1, 0.2, 0.3])
    half = student_quantile(0.975, 2) * 0.1 / np.sqrt(3)
    assert t["mean"] == pytest.approx(0.2)
    assert t["ci95"] == pytest.approx([0.2 - half, 0.2 + half])
    assert cluster_test([0.5])["ci95"] == [None, None]
    h = holm({"S1": 0.01, "S2": 0.04, "S3": 0.03})
    assert h["S1"]["p_holm"] == pytest.approx(0.03) and h["S1"]["reject"]
    assert h["S3"]["p_holm"] == pytest.approx(0.06) and not h["S3"]["reject"]
    assert h["S2"]["p_holm"] == pytest.approx(0.06)
    assert holm({"a": 0.001, "b": None})["b"]["p_holm"] == 1.0


def _loaded(grades: dict[str, dict[str, list[float]]], failed: bool = False) -> dict[str, Any]:
    ids = [f"e{k}" for k in range(len(next(iter(grades["S"].values()))))]
    return {
        "cluster": "X",
        "episodes": ids,
        "policies": {
            track: {
                name: {
                    i: {"grade": g, "failed": failed and name == "oracle"}
                    for i, g in zip(ids, v, strict=True)
                }
                for name, v in rows.items()
            }
            for track, rows in grades.items()
        },
        "arms": {},
    }


def test_validity_gates() -> None:
    def cluster(shift: float, failed: bool = False) -> dict[str, Any]:
        s = {"keep": [0.0, 0.0], "behaviour": [0.8 + shift] * 2, "random": [0.3] * 2}
        s |= {"forecast": [0.97] * 2, "oracle": [1.0] * 2}
        e = {**s, "forecast_team": s["forecast"], "forecast_self": [0.95] * 2}
        return _loaded({"S": s, "E": e}, failed)

    good = [cluster(0.0), cluster(0.02), cluster(-0.02)]
    assert gates(good, FROZEN)["passes"]
    close = [cluster(0.17), cluster(0.19), cluster(0.1)]  # practice reaches the planner
    assert not gates(close, FROZEN)["V2"]["passes"]
    broken = [cluster(0.0, failed=True), cluster(0.02), cluster(-0.02)]
    check = gates(broken, FROZEN)
    assert not check["V4"]["passes"] and not check["passes"]
    assert not gates([], FROZEN)["passes"]


def test_deviations_and_the_model_guard() -> None:
    assert deviations(FROZEN, FROZEN.clusters(), CONFIRMATORY_ARMS, CLEAN) == []
    found = deviations(replace(FROZEN, episodes=2), FROZEN.clusters(), (), CLEAN)
    assert found == ["episodes : 2 au lieu de 4"]
    assert "développement" in deviations(FROZEN, FROZEN.dev_clusters(), (), CLEAN)[0]
    assert "hors plan" in deviations(FROZEN, FROZEN.clusters()[:2], (), CLEAN)[0]
    dirty = {"commit": "0123abc", "dirty": True}
    assert "modifié" in deviations(FROZEN, FROZEN.clusters(), (), dirty)[0]
    assert "inconnu" in deviations(FROZEN, FROZEN.clusters(), (), {"commit": None})[0]
    assert "facultatifs" in deviations(FROZEN, FROZEN.clusters(), ("M-S-effets",), CLEAN)[0]
    model_guard(PLAN, [Cluster("A", 0), Cluster("C", 2)], limit=1)  # development: free
    model_guard(FROZEN, FROZEN.clusters(), None)
    with pytest.raises(ValueError, match="never a part"):
        model_guard(FROZEN, FROZEN.clusters()[:3], None)
    with pytest.raises(ValueError, match="frozen plan"):
        model_guard(replace(FROZEN, episodes=2), FROZEN.clusters(), None)
    with pytest.raises(ValueError, match="limit"):
        model_guard(FROZEN, FROZEN.clusters(), 2)


def _scripted(messages: Any) -> Completion:
    """An empty JSON object: the team agents keep their decisions; the solo protocol refuses
    it twice, then falls back to keeping its decisions."""
    return Completion("{}", "end_turn", 30, 10, "scripted")


def test_bench_runs_end_to_end_with_a_scripted_model(tmp_path: Path) -> None:
    out = tmp_path / "run"
    common: dict[str, Any] = {"price_in": 4.0, "price_out": 20.0, "git": CLEAN, "log": print}
    rep = run_bench(PLAN, [Cluster("A", 0)], out, model="scripted", backend=_scripted, **common)
    assert not rep["confirmatory"] and rep["arms"] == ["M-E", "M-S"]
    assert rep["principal"]["clusters"] == 1 and rep["principal"]["verdict"] == "indéterminé"
    assert set(rep["secondary"]) == {"S1", "S2", "S3"} and set(rep["holm"]) == {"S1", "S2", "S3"}
    by = rep["by_cluster"]["A0"]
    assert by["S"]["M-S"] == pytest.approx(by["S"]["keep"])  # keeping everything is `keep`
    assert by["E"]["M-E"] == pytest.approx(by["E"]["keep"])
    assert rep["principal"]["mean"] == pytest.approx(by["E"]["keep"] - by["E"]["behaviour"])
    solo, team = rep["usage"]["M-S"], rep["usage"]["M-E"]
    assert solo["decisions"] == PLAN.length and team["decisions"] == 2 * PLAN.length
    assert team["served_by"] == {"scripted": 2 * PLAN.length} and team["fallback_share"] == 0
    assert solo["calls"] == 2 * PLAN.length and solo["fallback_share"] == 1.0
    assert solo["refusals_per_decision"] == 2.0
    assert rep["cost_usd"]["M-S"] == pytest.approx(2 * PLAN.length * (30 * 4 + 10 * 20) / 1e6)
    assert json.loads((out / "estimate.json").read_text())["calls"] > 0
    text = (out / "report.md").read_text()
    assert "Banc v4 combiné" in text and "Critère principal" in text and "D9" in text
    again = run_bench(PLAN, [Cluster("A", 0)], out, model="scripted", report_only=True, **common)
    assert again["principal"]["mean"] == pytest.approx(rep["principal"]["mean"])
    with pytest.raises(ValueError, match="another model"):
        run_bench(PLAN, [Cluster("A", 0)], out, model="other", report_only=True, **common)
    with pytest.raises(ValueError, match="needs --price-in"):
        run_bench(PLAN, [Cluster("A", 0)], tmp_path / "x", model="m", backend=_scripted, git=CLEAN)


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from causaltwin.__main__ import main

    out = tmp_path / "bench"
    main(["bench", "--out", str(out), "--clusters", "C1", "--episodes", "1"])
    report = json.loads((out / "report.json").read_text())
    assert report["model"] is None and report["clusters"] == ["C1"]
    assert "grappes de développement : C1" in "\n".join(report["deviations"])
    assert "Portes de validité" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["bench", "--out", str(out), "--clusters", "Z9"])
    with pytest.raises(SystemExit, match="never a part"):
        main(["bench", "--out", str(tmp_path / "m"), "--clusters", "A11", "--model", "m",
              "--dry-run", "--price-in", "4", "--price-out", "20"])  # fmt: skip
