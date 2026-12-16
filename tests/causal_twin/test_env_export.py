"""Environment, post-training exports, CLI and the hospital adapter."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import numpy as np
import pytest

from causaltwin.__main__ import main
from causaltwin.env import TwinEnv
from causaltwin.export import ExportConfig, export_all, path_identification, read_jsonl
from causaltwin.pipeline import Prepared, run_export
from causaltwin.protocol import counterfactual_returns
from causaltwin.scm import CausalTwin

SMALL = ExportConfig(
    qa_per_pair=2, hint_states=4, preference_states=6, trajectories=1, effect_variants=3
)


def test_branches_share_common_random_numbers(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=5, mode="augmented", noise="gaussian")
    state = env.reset(3)
    assert state.entity.startswith("synthetic")
    first = counterfactual_returns(env, state, 5)
    again = counterfactual_returns(env, env.reset(3), 5)
    assert first == again  # same seed, same episode, same exogenous draws
    one, two = env.clone(state), env.clone(state)
    assert env.step(one, 0) == env.step(two, 0)
    promo = env.action_index({"promo": 1, "price": 10})
    assert first[promo] != first[0]


def test_replay_starts_from_real_history(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=7, mode="replay")
    state = env.reset(0, entity=2, start=50)
    assert state.entity == retail_prepared.panel.entities[2]  # pseudonymized token
    steps = 0
    while not env.done(state):  # logged actions, snapped to the action grid
        env.step(state, env.behaviour_action(state))
        steps += 1
    observed = retail_prepared.panel.values["demand"][2, 50:57]
    replayed = state.values["demand"][0, -7:]
    # logged prices move by 0.25 and the grid by 1: the replay is close, not exact (the
    # exact factual replay is tested on the model itself)
    assert steps == 7 and np.max(np.abs(replayed - observed)) < 3.0


def test_text_interface(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=3, mode="augmented", lang="fr")
    state = env.reset(1)
    text = env.render(state)
    assert "Actions possibles" in text and '{"promo": 0, "price": 10}' in text
    assert env.parse_action('Je choisis {"promo": 1, "price": 11.2}') == env.action_index(
        {"promo": 1, "price": 11}
    )
    assert env.parse_action("3") == 3
    with pytest.raises(ValueError):
        env.parse_action('{"discount": 1}')


def test_pre_decision_state_is_observable(churn_prepared: Prepared, churn_twin: CausalTwin) -> None:
    assert churn_twin.pre_decision == ("usage",)
    env = TwinEnv(churn_twin, churn_prepared.panel, horizon=1, mode="augmented")
    state = env.reset(0)
    observed = env.render(state).split("Observed state")[1].split("External")[0]
    assert "usage" in observed and "churn" not in observed  # usage is realized before acting
    returns = counterfactual_returns(env, state, 1)
    # expected reward: -1200 * P(churn), so the discount changes the return beyond its cost
    assert returns[1] - returns[0] != pytest.approx(-150.0)


def _parse_table(context: str) -> tuple[list[str], list[list[str]]]:
    lines = [line for line in context.splitlines() if line.startswith("|")]
    header = [c.strip() for c in lines[0].strip("|").split("|")]
    rows = [[c.strip() for c in line.strip("|").split("|")] for line in lines[2:]]
    return header, rows


def test_export_all_is_verifiable(
    tmp_path: Path, retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=5, mode="augmented", noise="gaussian")
    manifest = export_all(tmp_path, env, {"provenance": {}, "privacy": {}}, None, SMALL)
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((tmp_path / name).read_bytes()).hexdigest() == digest
    qa = read_jsonl(tmp_path / "causal_qa.jsonl")
    assert {r["rung"] for r in qa} == {1, 2, 3}
    assert all(
        r["status"] == "PROTOTYPE_UNVALIDATED" and r["context_source"] == "synthetic_twin"
        for r in qa
    )
    for r in (r for r in qa if r["rung"] == 1 and r["action"] == "promo"):
        header, rows = _parse_table(r["context"])
        a = np.array([float(row[header.index("promo")]) for row in rows])
        y = np.array([float(row[header.index("demand")]) for row in rows])
        recomputed = y[a == 1].mean() - y[a == 0].mean()
        assert abs(recomputed - r["answer"]) < 0.01 * max(1.0, abs(r["answer"]))  # 4 digits shown
    promo_r2 = [r for r in qa if r["rung"] == 2 and r["action"] == "promo"]
    assert promo_r2 and all(abs(r["answer"] - 8.0) < 1.5 for r in promo_r2)
    assert all(r["identification"]["label"] == "experiment" for r in promo_r2)
    hints = read_jsonl(tmp_path / "sdpo_hints.jsonl")
    for h in hints:
        assert h["teacher_only_fields"] == ["privileged"]
        assert (
            "counterfactual" not in h["prompt"] and h["privileged"]["best_action"] in h["actions"]
        )
    for p in read_jsonl(tmp_path / "preferences.jsonl"):
        assert p["agreement"] >= SMALL.agreement and p["chosen"] != p["rejected"]
    card = json.loads((tmp_path / "env_card.json").read_text())
    assert card["status"] == "PROTOTYPE_UNVALIDATED" and card["identification"]


def test_unidentified_effects_are_left_out(retail_prepared: Prepared) -> None:
    from dataclasses import replace

    twin = CausalTwin.fit(replace(retail_prepared.spec, experiments=()), retail_prepared.panel)
    assert path_identification(twin, "promo", "demand")[0] == "unidentified"
    env = TwinEnv(twin, retail_prepared.panel, horizon=3, mode="augmented")
    from causaltwin.export import causal_qa

    qa = causal_qa(env, SMALL, np.random.default_rng(0))
    assert qa and {r["action"] for r in qa} == {"price"}


def test_row_level_export_needs_permission(
    tmp_path: Path, retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    config = ExportConfig(row_level=True)
    with pytest.raises(PermissionError):
        run_export(retail_prepared, retail_twin, tmp_path, {}, None, config)


def test_cli_demo_init_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    small = [
        "--qa",
        "1",
        "--hints",
        "2",
        "--preferences",
        "2",
        "--trajectories",
        "1",
        "--variants",
        "2",
        "--repeats",
        "1",
    ]
    main(["demo", "--workdir", str(tmp_path / "churn"), "--domain", "churn", *small])
    out = capsys.readouterr().out
    assert '"truth_check"' in out
    check = json.loads((tmp_path / "churn" / "truth_check.json").read_text())
    assert check[0]["edge"] == "discount -> churn" and check[0]["truth"] == -0.9
    for name in (
        "twin.json",
        "build_report.md",
        "validation.md",
        "export/ENV_CARD.md",
        "export/manifest.json",
    ):
        assert (tmp_path / "churn" / name).exists()
    prepared_csv = (tmp_path / "churn" / "prepared" / "table_pseudonymized.csv").read_text()
    assert "@" not in prepared_csv and "ACC-" not in prepared_csv
    data = tmp_path / "churn" / "data" / "comptes.csv"
    main(
        [
            "init",
            "--data",
            str(data),
            "--out",
            str(tmp_path / "draft.json"),
            "--actions",
            "discount",
            "--outcomes",
            "churn",
        ]
    )
    draft = json.loads((tmp_path / "draft.json").read_text())
    assert draft["default_graph"] is True and draft["entity"] == "account_id"
    monkeypatch.setenv("CAUSALTWIN_KEY", "k" * 40)
    main(
        [
            "run",
            "--spec",
            str(tmp_path / "draft.json"),
            "--workdir",
            str(tmp_path / "draft"),
            *small,
        ]
    )
    report = json.loads((tmp_path / "draft" / "validation.json").read_text())
    assert any("default graph" in w for w in report["warnings"])
    qa = read_jsonl(tmp_path / "draft" / "export" / "causal_qa.jsonl")
    assert qa and all(r["identification"]["label"] == "assumed" for r in qa)
    assert re.search(r"assumed", (tmp_path / "draft" / "build_report.md").read_text())


def test_hospital_twin_is_one_domain() -> None:
    pytest.importorskip("hospitalos.twin")
    from causaltwin.adapters.hospital import demo_simulator
    from causaltwin.export import preferences, sdpo_hints

    sim = demo_simulator()
    rng = np.random.default_rng(0)
    hints = sdpo_hints(sim, 1, 3, rng)
    assert hints[0]["privileged"]["best_action"] in hints[0]["actions"]
    assert "Queue waiting for a bed" in hints[0]["prompt"]
    variants = sim.variants(2, rng)
    state = sim.reset(0)
    a = counterfactual_returns(variants[0], state, 3)
    b = counterfactual_returns(variants[1], state, 3)
    assert set(a) == set(b)  # compatible states across effect variants
    assert isinstance(preferences(variants, 1, 3, rng, agreement=0.0), list)
