"""Privacy prerequisites, anchored augmentation, lab formats, agentic interface, server,
versions."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from causaltwin.__main__ import main
from causaltwin.agentic import chat_episodes, parse_tool_call, tool_schema
from causaltwin.audit import audit_exports, dcr, prerequisites, require
from causaltwin.augment import anchoring_report, transitions, virtual_experiments
from causaltwin.env import TwinEnv
from causaltwin.export import ExportConfig, export_all, read_jsonl
from causaltwin.formats import (
    GRADER_SOURCE,
    baseline_outputs,
    load_grader,
    score,
)
from causaltwin.pipeline import Prepared, build, make_envs, prepare, run_export
from causaltwin.privacy import DEMO_KEY, Enclave, PrivacyError, mask_spec
from causaltwin.scm import CausalTwin
from causaltwin.server import EnvService, make_server
from causaltwin.spec import load_spec, spec_from_dict
from causaltwin.table import from_columns
from causaltwin.versioning import drift, load_index

SMALL = ExportConfig(
    qa_per_pair=2,
    hint_states=4,
    preference_states=4,
    trajectories=1,
    effect_variants=2,
    virtual_experiments=1,
    experiment_units=16,
    transition_states=3,
    episodes=2,
    plan_horizon=2,
    anchoring_episodes=4,
)


def _spec_dict(info: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(Path(info["spec"]).read_text())
    return data


def _masked(info: dict[str, Any]) -> Prepared:
    data = _spec_dict(info)
    data["privacy"].update(
        {
            "mask": ["demand", "price"],
            "aliases": {
                "promo": "lever_a",
                "price": {"alias": "lever_b", "description": "indice tarifaire"},
                "demand": "kpi",
                "store_id": "unit",
                "test_promo": "exp_1",
            },
            "public_name": "client_x",
        }
    )
    spec = spec_from_dict(data, str(Path(info["spec"]).parent))
    return prepare(spec, DEMO_KEY, demo_key=True)


# -- privacy ------------------------------------------------------------------------------------
def test_masking_and_aliases_are_coherent(
    retail_info: dict[str, Any], retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    masked = _masked(retail_info)
    spec = masked.spec
    assert spec.name == "client_x" and spec.entity == "unit"
    assert {"lever_a", "lever_b", "kpi"} <= set(spec.names("action", "outcome"))
    assert spec.variable("lever_b").description == "indice tarifaire"
    assert masked.experiments[0].spec.name == "exp_1"
    a_d, a_p = masked.enclave.factors["demand"], masked.enclave.factors["price"]
    assert np.nanmean(np.abs(masked.panel.values["kpi"])) == pytest.approx(100.0, rel=1e-6)
    twin = CausalTwin.fit(spec, masked.panel, masked.experiments)
    raw = {i.source: i.estimate for i in retail_twin.identification}
    new = {i.source: i.estimate for i in twin.identification}
    assert new["lever_a"] / a_d == pytest.approx(raw["promo"], rel=2e-3)  # experiment
    assert new["lever_b"] * a_p / a_d == pytest.approx(raw["price"], rel=2e-3)
    # the objective is unchanged in value: weights absorb the factors
    rows = from_columns({"price": [9.0, 11.0], "demand": [30.0, 45.0], "promo": [0.0, 1.0]})
    base = load_spec(Path(retail_info["spec"]))
    m_spec, factor = mask_spec(base, {"price": a_p, "demand": a_d})
    assert factor == 1.0

    def objective(s: Any, scale: dict[str, float]) -> float:
        total = 0.0
        for t in s.objective.terms:
            prod = np.full(rows.n_rows, t.weight)
            for n in t.variables:
                prod = prod * rows.numeric(n) * scale.get(n, 1.0)
            total += float(prod.sum())
        return total

    assert objective(m_spec, {"price": a_p, "demand": a_d}) == pytest.approx(objective(base, {}))
    assert m_spec.variable("price").levels == tuple(x * a_p for x in (8, 9, 10, 11, 12))
    text = json.dumps(twin.to_dict(), default=str)
    for word in ("promo", "demand", "price", "store_id", "retail_demo", "test_promo"):
        assert not re.search(rf"\b{word}\b", text), word
    assert "factor" not in text


def test_categories_aliased_and_periods_shifted(retail_prepared: Prepared) -> None:
    panel = retail_prepared.panel
    assert set(panel.categories["region"]) <= {"region_1", "region_2", "region_3", "region_4"}
    shown = dt.date.fromisoformat(panel.label(0))
    real = dt.date(2025, 1, 6)  # first date of the synthetic data
    assert shown != real and shown.weekday() == real.weekday()
    assert retail_prepared.enclave.offset % 7 == 0 and retail_prepared.enclave.offset != 0
    assert {"nord", "sud", "est", "ouest"} <= retail_prepared.enclave.tokens


def test_minimization_keeps_only_needed_columns(churn_prepared: Prepared) -> None:
    names = set(churn_prepared.table.names)
    assert "contact_email" not in names
    assert churn_prepared.privacy.to_dict()["data_minimization"]["kept_columns"] == len(names)


def test_demo_key_needs_synthetic_data(retail_info: dict[str, Any]) -> None:
    data = _spec_dict(retail_info)
    data["privacy"]["synthetic_data"] = False
    spec = spec_from_dict(data, str(Path(retail_info["spec"]).parent))
    with pytest.raises(PrivacyError, match="synthetic"):
        prepare(spec, DEMO_KEY, demo_key=True)


def test_audit_fails_closed_without_echoing_values(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    raw_store = "MAG-007"
    records = {
        "x.jsonl": [
            {"prompt": f"store {raw_store} region nord"},
            {"note": "write to jane.doe@example.com"},
        ]
    }
    enclave = Enclave(tokens={raw_store, "nord"})
    with pytest.raises(PrivacyError) as err:
        audit_exports(records, enclave, retail_prepared.spec, retail_prepared.panel, [], True)
    report = err.value.report
    assert report is not None and not report["passes"]
    kinds = {f["kind"] for f in report["identifiers"]["findings"]}
    assert kinds == {"raw_token", "email"}
    assert raw_store not in json.dumps(report) and "jane" not in json.dumps(report)


def test_dcr_detects_copies(retail_prepared: Prepared) -> None:
    panel = retail_prepared.panel
    cols = ["promo", "price", "demand", "temperature"]
    real_rows = [{c: float(panel.values[c][e, 40]) for c in cols} for e in range(10)]
    copied = dcr(panel, real_rows, cols)
    assert copied["copy_share"] == 1.0
    shifted = [{c: v + 0.5 for c, v in r.items()} for r in real_rows]
    assert dcr(panel, shifted, cols)["copy_share"] == 0.0


def test_prerequisites_gate(retail_prepared: Prepared) -> None:
    ok = prerequisites(retail_prepared.spec, retail_prepared.privacy, False, 0.2)
    assert ok["passes"]
    too_anchored = prerequisites(retail_prepared.spec, retail_prepared.privacy, False, 0.9)
    with pytest.raises(PrivacyError, match="history_anchor"):
        require(too_anchored)


# -- augmentation -------------------------------------------------------------------------------
def test_anchor_mixes_history(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    panel = retail_prepared.panel
    full = TwinEnv(retail_twin, panel, horizon=5, mode="augmented", noise="gaussian", anchor=1.0)
    state = full.reset(4, entity=3, start=60)
    window = slice(state.origin, state.origin + state.stop)
    hist = full._abducted["demand"][3:4, window]
    noise = state.noise["demand"]
    assert np.allclose(noise, np.where(np.isnan(hist), noise, hist))
    assert np.allclose(state.values["temperature"][0], panel.values["temperature"][3, window])
    free = TwinEnv(retail_twin, panel, horizon=5, mode="augmented", noise="gaussian")
    other = free.reset(4, entity=3, start=60)
    assert not np.allclose(other.noise["demand"], state.noise["demand"])


def test_scenarios_shift_drivers_and_stress_effects(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    envs = make_envs(
        retail_twin, retail_prepared.panel, dataclasses.replace(SMALL, driver_jitter=0)
    )
    by = {e.scenario_name: e for e in envs}
    assert set(by) == {"historical", "canicule", "volatilite", "promo_affaiblie"}
    base, hot = by["historical"].reset(11), by["canicule"].reset(11)
    assert np.allclose(hot.values["temperature"], base.values["temperature"] + 6.0)
    coef = retail_twin.equations["demand"].coef[retail_twin.equations["demand"].index("promo")]
    assert by["promo_affaiblie"].scenario_effects[("demand", "promo", 0)] == pytest.approx(
        0.5 * coef
    )
    report = anchoring_report(by["historical"], episodes=6)
    assert report["variables"]["demand"]["coverage_p1_p99"] > 0.8


def test_epistemic_effects(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=3, mode="augmented")
    rng = np.random.default_rng(0)
    draws = [env.sample_effects(rng, epistemic=True)[("demand", "promo", 0)] for _ in range(300)]
    eq = retail_twin.equations["demand"]
    j = eq.index("promo")
    assert np.mean(draws) == pytest.approx(eq.coef[j], abs=4 * eq.se[j] / np.sqrt(300) + 1e-9)
    assert np.std(draws) == pytest.approx(eq.se[j], rel=0.25)
    assert env.sample_effects(rng, epistemic=False) == {}


def test_virtual_experiments_and_transitions(
    retail_prepared: Prepared, retail_twin: CausalTwin
) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=3, mode="augmented")
    rng = np.random.default_rng(2)
    vx = virtual_experiments(env, 2, 30, rng)
    assert {r["action"] for r in vx} == {"promo", "price"}
    for r in vx:
        assert r["n_treated"] == r["n_control"] == 15
        assert abs(r["answer"] - r["twin_sample_effect"]) < 5 * r["welch_se"] + 1e-6
    tr = transitions(env, 2, rng)
    assert len(tr) == 2 * len(env.action_table)
    first = [t for t in tr if t["state_id"].endswith("-0")]
    assert len({t["observation"]["entity"] for t in first}) == 1  # one state, every action
    assert len({round(t["reward"], 6) for t in first}) > 1


# -- agentic interface --------------------------------------------------------------------------
def test_tool_schema_and_calls(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    env = TwinEnv(retail_twin, retail_prepared.panel, horizon=3, mode="augmented")
    schema = tool_schema(env)
    params = schema["function"]["parameters"]
    assert params["properties"]["price"]["enum"] == [8, 9, 10, 11, 12]
    assert params["required"] == ["promo", "price"]
    expected = env.action_index({"promo": 1, "price": 9})
    call = {
        "id": "c00000001",
        "type": "function",
        "function": {"name": "set_levers", "arguments": '{"promo": 1, "price": 9}'},
    }
    assert parse_tool_call(env, call) == expected
    assert parse_tool_call(env, {"promo": 1, "price": 9}) == expected
    with pytest.raises(ValueError):
        parse_tool_call(env, {"name": "other", "arguments": {}})
    episodes = chat_episodes(env, 3, 2, np.random.default_rng(0))
    for ep in episodes:
        roles = [m["role"] for m in ep["messages"]]
        assert roles[:2] == ["system", "user"] and roles[-1] == "assistant"
        calls = [m for m in ep["messages"] if m.get("tool_calls")]
        tools = [m for m in ep["messages"] if m["role"] == "tool"]
        assert len(calls) == len(tools) == env.horizon
        for c, t in zip(calls, tools, strict=True):
            call_id = c["tool_calls"][0]["id"]
            assert t["tool_call_id"] == call_id and re.fullmatch(r"[A-Za-z0-9]{9}", call_id)
    assert np.mean([ep["advantage_vs_default"] for ep in episodes]) > 0


def test_server(retail_prepared: Prepared, retail_twin: CausalTwin) -> None:
    envs = make_envs(retail_twin, retail_prepared.panel, SMALL)
    service = EnvService(envs, max_sessions=2)
    status, spec = service.handle("GET", "/spec", {})
    assert status == 200 and spec["tool"]["function"]["name"] == "set_levers"
    status, reset = service.handle("POST", "/reset", {"seed": 5, "scenario": "canicule"})
    assert status == 200 and reset["scenario"] == "canicule"
    sid = reset["session"]
    status, step = service.handle("POST", "/step", {"session": sid, "action": '{"promo": 1}'})
    assert status == 200 and step["action"] == '{"promo": 1, "price": 10}'
    status, _ = service.handle("POST", "/step", {"session": sid, "action_index": 99})
    assert status == 400
    service.handle("POST", "/reset", {})
    assert service.handle("POST", "/reset", {})[0] == 429
    assert service.handle("POST", "/close", {"session": sid})[0] == 200
    token = "t0ken-" + "x" * 24
    server = make_server(service, port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"{url}/health")
        assert err.value.code == 401
        request = urllib.request.Request(
            f"{url}/health", headers={"Authorization": f"Bearer {token}"}
        )
        with urllib.request.urlopen(request) as response:
            assert json.loads(response.read())["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()


# -- lab formats and full export ------------------------------------------------------------------
def test_export_lab_formats_and_grader(
    retail_prepared: Prepared, retail_twin: CausalTwin, tmp_path: Path
) -> None:
    config = dataclasses.replace(SMALL, ood_scenarios=("canicule",))
    _, report = build(retail_prepared, tmp_path)
    manifest = run_export(retail_prepared, retail_twin, tmp_path, report, None, config)
    out = tmp_path / "export"
    assert (out / "privacy_audit.json").exists() and (out / "prerequisites.json").exists()
    assert manifest["canary"].startswith("CAUSALTWIN CANARY GUID")
    lab = out / "lab"
    for name in ("sft_chat", "dpo_openai", "dpo_trl"):
        for split in ("train", "val", "test", "test_ood"):
            path = lab / f"{name}.{split}.jsonl"
            if path.exists():
                meta = read_jsonl(lab / f"{name}.{split}.meta.jsonl")
                assert len(read_jsonl(path)) == len(meta)
                assert {m["split"] for m in meta} == {split}
    assert (lab / "rft.test_ood.jsonl").exists()
    ood = read_jsonl(lab / "rft.test_ood.jsonl")
    assert {r["scenario"] for r in ood} == {"canicule"}
    dpo = read_jsonl(lab / "dpo_openai.train.jsonl")[0]
    assert set(dpo) == {"input", "preferred_output", "non_preferred_output"}
    trl = read_jsonl(lab / "dpo_trl.train.jsonl")[0]
    assert set(trl) == {"prompt", "chosen", "rejected"}
    sft = read_jsonl(lab / "sft_chat.train.jsonl")
    assert any("tools" in r for r in sft)  # tool-calling episodes
    assert all(set(r) <= {"messages", "tools"} for r in sft)
    items = [r for split in ("train", "val", "test", "test_ood") for r in _maybe(lab, split)]
    oracle = {
        r["id"]: (
            r["reference_answer"] if r["kind"] == "action" else f"Answer: {r['reference_answer']}"
        )
        for r in items
    }
    assert score(items, oracle)["mean"] == pytest.approx(1.0)
    naive = score(items, baseline_outputs(items, "naive"))
    assert naive["trap"]["n"] > 0 and naive["trap"]["mean"] < 1.0
    grader = json.loads((lab / "grader.json").read_text())
    assert grader["source"] == GRADER_SOURCE.strip()
    text = "\n".join(p.read_text() for p in out.rglob("*.jsonl"))
    assert "MAG-" not in text and not re.search(r"\b(nord|ouest)\b", text)
    groups: dict[str, set[str]] = {}
    for split in ("train", "val", "test"):
        path = lab / f"sft_chat.{split}.meta.jsonl"
        for m in read_jsonl(path) if path.exists() else []:
            groups.setdefault(m["group"], set()).add(m["split"])
    assert all(len(s) == 1 for s in groups.values())  # a context never straddles splits


def _maybe(lab: Path, split: str) -> list[dict[str, Any]]:
    path = lab / f"rft.{split}.jsonl"
    return read_jsonl(path) if path.exists() else []


def test_grader_partial_credit() -> None:
    grade = load_grader()
    item = {"kind": "numeric", "reference_answer": 10.0, "tolerance": 1.0}
    assert grade({"output_text": "so...\nAnswer: 10,5"}, item) == 1.0
    assert grade({"output_text": "Answer: 13"}, item) == pytest.approx(0.5)
    assert grade({"output_text": "no number"}, item) == 0.0
    action = {
        "kind": "action",
        "action_returns": {'{"a": 0}': 1.0, '{"a": 1}': 3.0, '{"a": 2}': 2.0},
        "default_levels": {"a": 0},
    }
    assert grade({"output_text": 'I pick {"a": 1}'}, action) == 1.0
    assert grade({"output_text": '{"a": 2}'}, action) == pytest.approx(0.5)
    assert grade({"output_json": {"a": 0}}, action) == 0.0


def test_shards_do_not_depend_on_processes(
    retail_prepared: Prepared, retail_twin: CausalTwin, tmp_path: Path
) -> None:
    config = dataclasses.replace(
        SMALL, shards=2, episodes=0, transition_states=0, virtual_experiments=0, lab=False
    )
    env = make_envs(retail_twin, retail_prepared.panel, dataclasses.replace(config, scenarios=()))
    one = export_all(tmp_path / "a", env, {}, None, config)
    two = export_all(tmp_path / "b", env, {}, None, dataclasses.replace(config, jobs=2))
    assert one["files"]["causal_qa.jsonl"] == two["files"]["causal_qa.jsonl"]
    assert one["files"]["sdpo_hints.jsonl"] == two["files"]["sdpo_hints.jsonl"]


# -- versions -------------------------------------------------------------------------------------
def test_versions_and_drift(
    retail_info: dict[str, Any], retail_prepared: Prepared, tmp_path: Path
) -> None:
    _, first = build(retail_prepared, tmp_path)
    _, again = build(retail_prepared, tmp_path)
    assert first["version"]["version"] == again["version"]["version"] == 1
    spec = load_spec(Path(retail_info["spec"]))
    recent = prepare(spec, DEMO_KEY, demo_key=True, window=90)
    _, second = build(recent, tmp_path)
    index = load_index(tmp_path)
    assert len(index) == 2 and index[1]["parent"] == index[0]["hash"]
    old = json.loads((tmp_path / "versions" / index[0]["folder"] / "twin.json").read_text())
    new = json.loads((tmp_path / "versions" / index[1]["folder"] / "twin.json").read_text())
    report = drift(old, new, index[0], index[1])
    assert report["data"]["new_periods"] == 90 - 182
    edges = {e["edge"]: e for e in report["effects"]}
    assert edges["promo -> demand"]["z"] is not None


def test_cli_refresh_and_score(retail_info: dict[str, Any], tmp_path: Path) -> None:
    spec = str(retail_info["spec"])
    work = str(tmp_path / "w")
    main(["refresh", "--spec", spec, "--workdir", work, "--demo-key", "--skip-validation"])
    main(
        [
            "refresh",
            "--spec",
            spec,
            "--workdir",
            work,
            "--demo-key",
            "--skip-validation",
            "--window",
            "120",
        ]
    )
    report = json.loads((tmp_path / "w" / "drift.json").read_text())
    assert "effects" in report and (tmp_path / "w" / "drift.md").exists()
    lab = tmp_path / "items.jsonl"
    lab.write_text(
        json.dumps({"id": "q1", "kind": "numeric", "reference_answer": 2.0, "tolerance": 0.1})
        + "\n"
    )
    preds = tmp_path / "preds.jsonl"
    preds.write_text(json.dumps({"id": "q1", "output_text": "Answer: 2.05"}) + "\n")
    out = tmp_path / "score.json"
    main(["score", "--items", str(lab), "--predictions", str(preds), "--out", str(out)])
    assert json.loads(out.read_text())["mean"] == 1.0
