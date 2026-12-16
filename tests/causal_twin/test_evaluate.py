"""Evaluation harness and context answerability."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest

from causaltwin.__main__ import main
from causaltwin.answerability import context_oracle
from causaltwin.evaluate import (
    Completion,
    anthropic_backend,
    estimate,
    load_items,
    load_predictions,
    render_report,
    report,
    run,
    split_system,
)
from causaltwin.export import ExportConfig, read_jsonl
from causaltwin.formats import baseline_outputs, grades
from causaltwin.pipeline import Prepared, build, run_export
from causaltwin.scm import CausalTwin
from causaltwin.spec import TwinSpec


def _spec(edges: list[tuple[str, str]], binary: tuple[str, ...] = ()) -> TwinSpec:
    fake = SimpleNamespace(
        edges=[SimpleNamespace(source=s, target=t, lag=0) for s, t in edges],
        variable=lambda name: SimpleNamespace(type="binary" if name in binary else "numeric"),
    )
    return cast(TwinSpec, fake)


def _rows(**cols: np.ndarray[Any, Any]) -> list[dict[str, float]]:
    n = len(next(iter(cols.values())))
    return [{k: float(v[i]) for k, v in cols.items()} for i in range(n)]


def test_context_oracle_linear_confounded_and_mediated() -> None:
    rng = np.random.default_rng(0)
    n = 600
    z = rng.normal(size=n)
    x = z + rng.normal(size=n)
    y = 2.0 * x + 3.0 * z + rng.normal(size=n)
    spec = _spec([("z", "x"), ("z", "y"), ("x", "y")])
    rows = _rows(x=x, y=y, z=z)
    oracle = context_oracle(spec, ["x", "y"], rows, ["x", "y", "z"], set(), set(), "x", "y")
    assert oracle is not None and oracle.identifiable
    assert oracle.intervention(0.0, 2.0) == pytest.approx(2.0, abs=0.1)
    cf = oracle.counterfactual(3, rows[3]["x"] + 1.0)
    assert cf == pytest.approx(rows[3]["y"] + 2.0, abs=0.1)
    hidden = context_oracle(spec, ["x", "y"], rows, ["x", "y"], set(), set(), "x", "y")
    assert hidden is not None and not hidden.identifiable
    assert hidden.intervention(0.0, 1.0) > 2.5  # the confounded slope

    m = 0.5 * x + rng.normal(size=n)
    y2 = 2.0 * x + 4.0 * m + rng.normal(size=n)
    spec2 = _spec([("x", "m"), ("m", "y"), ("x", "y")])
    rows2 = _rows(x=x, m=m, y=y2)
    mediated = context_oracle(
        spec2, ["x", "m", "y"], rows2, ["x", "m", "y"], set(), set(), "x", "y"
    )
    assert mediated is not None and mediated.mediators == ["m"]
    assert mediated.intervention(0.0, 1.0) == pytest.approx(4.0, abs=0.2)


def test_context_oracle_logistic() -> None:
    rng = np.random.default_rng(1)
    n = 4000
    x = (rng.uniform(size=n) < 0.5).astype(float)
    p = 1.0 / (1.0 + np.exp(-(-1.0 + 1.5 * x)))
    y = (rng.uniform(size=n) < p).astype(float)
    spec = _spec([("x", "y")], binary=("x",))
    oracle = context_oracle(spec, ["y"], _rows(x=x, y=y), ["x", "y"], set(), {"y"}, "x", "y")
    assert oracle is not None
    truth = 1.0 / (1.0 + np.exp(-0.5)) - 1.0 / (1.0 + np.exp(1.0))
    assert oracle.intervention(0.0, 1.0) == pytest.approx(truth, abs=0.03)
    i = int(np.flatnonzero((x == 0) & (y == 0))[0])
    prob = oracle.counterfactual(i, 1.0)
    assert 0.0 < prob < 1.0


def test_retail_items_carry_answerability(
    retail_prepared: Prepared, retail_twin: CausalTwin, tmp_path: Path
) -> None:
    config = ExportConfig(
        qa_per_pair=2,
        hint_states=2,
        preference_states=2,
        trajectories=1,
        effect_variants=2,
        virtual_experiments=1,
        experiment_units=16,
        transition_states=2,
        episodes=1,
        plan_horizon=2,
        anchoring_episodes=4,
    )
    _, rep = build(retail_prepared, tmp_path)
    run_export(retail_prepared, retail_twin, tmp_path, rep, None, config)
    lab = tmp_path / "export" / "lab"
    items = load_items(sorted(lab.glob("rft.*.jsonl")))
    numeric = [i for i in items if i["kind"] == "numeric"]
    assert numeric and all("context_answer" in i for i in numeric)
    assert all(i["domain"] for i in items)
    context = grades(items, baseline_outputs(items, "context"))
    ceiling = {i["id"]: g for i, g in zip(items, context, strict=True)}
    for i in numeric:
        if i["type"] in ("association", "virtual_experiment"):
            assert ceiling[i["id"]] == pytest.approx(1.0)
    confounded = [i for i in numeric if "-r2-promo-" in i["id"]]
    assert confounded and all(i["context_identifiable"] is False for i in confounded)
    adjusted = [i for i in numeric if "-r2-price-" in i["id"]]
    assert adjusted and all(i["context_identifiable"] is True for i in adjusted)


def _items(n: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"q{k}",
            "domain": "toy",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": f"question {k}"},
            ],
            "kind": "numeric",
            "type": "intervention",
            "reference_answer": float(k),
            "tolerance": 0.1,
            "naive_answer": float(k) + 5.0,
            "context_answer": float(k) + 0.05,
            "context_identifiable": True,
            "trap": k % 2 == 0,
        }
        for k in range(n)
    ]


def _oracle(messages: Any) -> Completion:
    k = int(str(messages[-1]["content"]).split()[-1])
    return Completion(f"Reasoning.\nAnswer: {k}", "end_turn", 100, 50, "test-model")


def test_run_resumes_and_stops_after_errors(tmp_path: Path) -> None:
    items = _items(6)
    out = tmp_path / "predictions.jsonl"
    first = run(items, _oracle, out, concurrency=2, limit=2)
    assert first["answered"] == 2
    second = run(items, _oracle, out, concurrency=3)
    assert second["answered"] == 4 and second["skipped"] == 2
    assert len(load_predictions(out)) == 6

    def broken(messages: Any) -> Completion:
        raise RuntimeError("invalid x-api-key")

    other = tmp_path / "broken.jsonl"
    counts = run(items, broken, other, concurrency=1, max_consecutive_errors=3)
    assert counts["errors"] == 3 and counts["stopped_early"] == 1
    assert load_predictions(other) == {}
    assert all(r["error"].startswith("RuntimeError") for r in read_jsonl(other))


def test_report_against_baselines(tmp_path: Path) -> None:
    items = _items(8)
    out = tmp_path / "p.jsonl"
    run(items, _oracle, out, concurrency=4)
    rep = report(items, load_predictions(out), "test-model", {"effort": "x"}, 4.0, 20.0)
    everything = rep["groups"]["all"]
    assert everything["model"]["mean"] == pytest.approx(1.0)
    assert everything["naive"] == pytest.approx(0.0)
    assert everything["minus_naive"]["ci95"][0] > 0.9
    assert everything["context_fidelity"]["mean"] == pytest.approx(1.0)
    assert rep["usage"]["cost_usd"] == pytest.approx((800 * 4 + 400 * 20) / 1e6)
    assert rep["usage"]["served_by"] == {"test-model": 8}
    assert "trap" in rep["groups"] and "domain toy" in rep["groups"]
    text = render_report(rep)
    assert text.startswith("# Évaluation — test-model") and "contexte" in text
    est = estimate(items, 1000.0, 4.0, 20.0)
    assert est["items"] == 8 and est["cost_usd"] > 0


def test_anthropic_backend_request_shape() -> None:
    calls: list[dict[str, Any]] = []

    class Stream:
        def __init__(self, params: dict[str, Any]) -> None:
            calls.append(params)

        def __enter__(self) -> Stream:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_final_message(self) -> Any:
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="thinking", thinking=""),
                    SimpleNamespace(type="text", text="Answer: 3"),
                ],
                usage=SimpleNamespace(input_tokens=11, output_tokens=7),
                stop_reason="end_turn",
                model="served-model",
            )

    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **p: Stream(p)),
        beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **p: Stream(p))),
    )
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    done = anthropic_backend("some-model", max_tokens=99, effort="high", client=client)(messages)
    assert done == Completion("Answer: 3", "end_turn", 11, 7, "served-model")
    assert calls[0] == {
        "model": "some-model",
        "max_tokens": 99,
        "messages": [{"role": "user", "content": "U"}],
        "system": "S",
        "output_config": {"effort": "high"},
        "thinking": {"type": "adaptive"},
    }
    anthropic_backend("m", effort=None, thinking=None, fallbacks="default", client=client)(messages)
    assert calls[1]["fallbacks"] == "default" and calls[1]["betas"]
    assert "output_config" not in calls[1] and "thinking" not in calls[1]
    assert split_system([{"role": "user", "content": "u"}]) == (
        None,
        [{"role": "user", "content": "u"}],
    )


def test_cli_evaluate_report_only_and_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    items = _items(4)
    path = tmp_path / "rft.test.jsonl"
    path.write_text("".join(json.dumps(i) + "\n" for i in items))
    out = tmp_path / "eval"
    run(items[:3], _oracle, out / "predictions.jsonl")
    main(["evaluate", "--items", str(path), "--model", "test-model", "--out", str(out),
          "--report-only", "--price-in", "4", "--price-out", "20"])  # fmt: skip
    rep = json.loads((out / "report.json").read_text())
    assert rep["answered"] == 3 and rep["missing"] == 1
    assert len(read_jsonl(out / "graded.jsonl")) == 4
    assert (out / "report.md").read_text().startswith("# Évaluation")
    capsys.readouterr()
    main(["evaluate", "--items", str(path), "--model", "m", "--out", str(out), "--dry-run",
          "--price-in", "4", "--price-out", "20"])  # fmt: skip
    assert json.loads(capsys.readouterr().out)["items"] == 4
