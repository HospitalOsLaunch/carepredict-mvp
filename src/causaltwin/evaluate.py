"""Measure a model on exported RFT items.

`run` sends each item's messages to a backend and appends every answer to
`predictions.jsonl` as it arrives, so an interrupted run resumes where it stopped (answers
that failed are asked again). `report` grades the answers with the exported grader and puts
them beside the baselines:

- `naive` (the association given as the causal effect) and `default` (0, default action);
- `context`: what the rows shown allow with the declared graph (answerability.py), the
  ceiling from the prompt alone;
- `context_fidelity`: the model's numeric answers graded against `context_answer` instead
  of the twin's answer. It separates "computes correctly on the data shown" from "knows what
  the data do not show".

Means come with a 95 % bootstrap interval over items, and the differences to the baselines
with a paired bootstrap interval.

The model is always an argument; nothing here names one. `anthropic_backend` uses the
official SDK (imported on first use, `pip install anthropic`); any callable from messages to a
`Completion` is a backend, which is how other providers plug in. Outputs from elsewhere can
also be scored with `python -m causaltwin score --predictions`.
"""

from __future__ import annotations

import importlib
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .export import read_jsonl
from .formats import STATUS, baseline_outputs, grades, load_grader

Message = Mapping[str, Any]


@dataclass(frozen=True)
class Completion:
    """One answer and what it cost."""

    text: str
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    served_by: str | None = None


Backend = Callable[[Sequence[Message]], Completion]


def split_system(messages: Sequence[Message]) -> tuple[str | None, list[dict[str, Any]]]:
    """System text apart from the conversation (the Messages API takes it separately)."""
    system = [str(m["content"]) for m in messages if m.get("role") == "system"]
    rest = [
        {"role": m["role"], "content": m["content"]} for m in messages if m.get("role") != "system"
    ]
    return ("\n\n".join(system) if system else None), rest


def anthropic_backend(
    model: str,
    max_tokens: int = 32000,
    effort: str | None = "high",
    thinking: str | None = "adaptive",
    fallbacks: str | None = None,
    client: Any = None,
) -> Backend:
    """Claude through the official SDK, streamed (long thinking stays under HTTP timeouts).

    `effort` goes to `output_config`; `thinking="adaptive"` is sent explicitly so that a model
    whose default is no thinking is measured the same way (None omits the field).
    `fallbacks` (e.g. "default") lets the API rerun a declined request on another model; it
    is off by default because a measurement must come from the model named, and the model
    that answered is recorded in `served_by` either way."""
    if client is None:
        sdk: Any = importlib.import_module("anthropic")
        client = sdk.Anthropic(max_retries=4)

    def call(messages: Sequence[Message]) -> Completion:
        system, rest = split_system(messages)
        params: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": rest}
        if system:
            params["system"] = system
        if effort:
            params["output_config"] = {"effort": effort}
        if thinking:
            params["thinking"] = {"type": thinking}
        if fallbacks:
            stream = client.beta.messages.stream(
                betas=["server-side-fallback-2026-07-01"], fallbacks=fallbacks, **params
            )
        else:
            stream = client.messages.stream(**params)
        with stream as s:
            message = s.get_final_message()
        text = "".join(b.text for b in message.content if b.type == "text")
        usage = message.usage
        return Completion(
            text=text,
            stop_reason=message.stop_reason,
            input_tokens=int(usage.input_tokens or 0),
            output_tokens=int(usage.output_tokens or 0),
            served_by=message.model,
        )

    return call


# -- items and predictions ------------------------------------------------------------------------
def load_items(paths: Iterable[Path], splits: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Items from RFT files, first occurrence of an id kept, optionally some splits only."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for path in paths:
        for item in read_jsonl(path):
            if item["id"] in seen or (splits and item.get("split") not in splits):
                continue
            seen.add(item["id"])
            items.append(item)
    return items


def load_predictions(path: Path) -> dict[str, dict[str, Any]]:
    """The last successful answer per id."""
    out: dict[str, dict[str, Any]] = {}
    if path.exists():
        for record in read_jsonl(path):
            if record.get("error") is None:
                out[str(record["id"])] = record
    return out


def _ask(backend: Backend, item: Mapping[str, Any]) -> dict[str, Any]:
    start = time.monotonic()
    record: dict[str, Any] = {"id": item["id"]}
    try:
        record.update(asdict(backend(item["messages"])))
        record["output_text"] = record.pop("text")
        record["error"] = None
    except Exception as exc:  # any provider: recorded, retried on the next run
        record.update(output_text=None, error=f"{type(exc).__name__}: {exc}"[:500])
    record["seconds"] = round(time.monotonic() - start, 2)
    return record


def run(
    items: Sequence[Mapping[str, Any]],
    backend: Backend,
    out: Path,
    concurrency: int = 8,
    limit: int | None = None,
    max_consecutive_errors: int = 5,
    progress: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """Ask every item not yet answered in `out`; stops early after
    `max_consecutive_errors` failures in a row (a wrong key or model fails every call)."""
    done = load_predictions(out)
    todo = [i for i in items if i["id"] not in done]
    if limit is not None:
        todo = todo[:limit]
    out.parent.mkdir(parents=True, exist_ok=True)
    counts = {"asked": 0, "answered": 0, "errors": 0, "skipped": len(items) - len(todo)}
    streak = 0
    queue = iter(todo)
    with ThreadPoolExecutor(max(1, concurrency)) as pool, out.open("a") as fh:
        running: set[Future[dict[str, Any]]] = set()

        def fill() -> None:
            while len(running) < max(1, concurrency) and streak < max_consecutive_errors:
                item = next(queue, None)
                if item is None:
                    return
                running.add(pool.submit(_ask, backend, item))

        fill()
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                running.discard(future)
                record = future.result()
                fh.write(json.dumps(record) + "\n")
                fh.flush()
                counts["asked"] += 1
                if record["error"] is None:
                    counts["answered"] += 1
                    streak = 0
                else:
                    counts["errors"] += 1
                    streak += 1
                if progress is not None:
                    progress(counts["asked"], len(todo), record)
            fill()
    counts["stopped_early"] = int(streak >= max_consecutive_errors)
    return counts


# -- report ---------------------------------------------------------------------------------------
def _interval(values: Sequence[float], rng: np.random.Generator, n: int = 2000) -> list[float]:
    x = np.asarray(values, dtype=float)
    if len(x) == 0:
        return [float("nan"), float("nan")]
    means = x[rng.integers(0, len(x), size=(n, len(x)))].mean(axis=1)
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def _summary(values: Sequence[float], rng: np.random.Generator) -> dict[str, Any]:
    return {
        "n": len(values),
        "mean": float(np.mean(values)) if len(values) else None,
        "ci95": _interval(values, rng),
    }


def _fidelity(items: Sequence[Mapping[str, Any]], outputs: Mapping[str, str]) -> list[float | None]:
    """Numeric answers graded against the context answer (None when not applicable)."""
    grade = load_grader()
    out: list[float | None] = []
    for item in items:
        text = outputs.get(item["id"])
        ref = item.get("context_answer")
        if item.get("kind") != "numeric" or ref is None or text is None:
            out.append(None)
            continue
        out.append(float(grade({"output_text": text}, {**item, "reference_answer": ref})))
    return out


def _group(item: Mapping[str, Any]) -> str:
    if item.get("kind") == "action":
        return "decision"
    kind = str(item.get("type"))
    if kind in ("intervention", "counterfactual", "counterfactual_probability"):
        ok = item.get("context_identifiable")
        kind += "" if ok is None else (" (identifiable)" if ok else " (not identifiable)")
    return kind


def report(
    items: Sequence[Mapping[str, Any]],
    predictions: Mapping[str, Mapping[str, Any]],
    model: str,
    settings: Mapping[str, Any] | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Scores of the model and of the baselines on the same items."""
    rng = np.random.default_rng(seed)
    outputs = {i: str(p.get("output_text") or "") for i, p in predictions.items()}
    model_grades = [0.0 if g is None else g for g in grades(items, outputs)]
    base = {
        k: [0.0 if g is None else g for g in grades(items, baseline_outputs(items, k))]
        for k in ("naive", "default", "context")
    }
    fidelity = _fidelity(items, outputs)
    groups: dict[str, list[int]] = {}
    for j, item in enumerate(items):
        groups.setdefault(_group(item), []).append(j)
        groups.setdefault(
            "numeric" if item.get("kind") == "numeric" else "all decisions", []
        ).append(j)
        groups.setdefault("trap" if item.get("trap") else "_", []).append(j)
        groups.setdefault(f"domain {item.get('domain', '?')}", []).append(j)
    groups.pop("_", None)
    groups.pop("all decisions", None)
    groups["all"] = list(range(len(items)))

    table: dict[str, Any] = {}
    for name, idx in sorted(groups.items()):
        row: dict[str, Any] = {"model": _summary([model_grades[j] for j in idx], rng)}
        for k, values in base.items():
            row[k] = float(np.mean([values[j] for j in idx]))
        diffs = {k: [model_grades[j] - base[k][j] for j in idx] for k in ("naive", "context")}
        row["minus_naive"] = _summary(diffs["naive"], rng)
        row["minus_context"] = _summary(diffs["context"], rng)
        fid = [f for f in (fidelity[j] for j in idx) if f is not None]
        row["context_fidelity"] = _summary(fid, rng) if fid else None
        table[name] = row

    answered = [predictions[i["id"]] for i in items if i["id"] in predictions]
    tokens_in = sum(int(p.get("input_tokens") or 0) for p in answered)
    tokens_out = sum(int(p.get("output_tokens") or 0) for p in answered)
    cost = None
    if price_in is not None and price_out is not None:
        cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
    stops: dict[str, int] = {}
    served: dict[str, int] = {}
    for p in answered:
        stops[str(p.get("stop_reason"))] = stops.get(str(p.get("stop_reason")), 0) + 1
        served[str(p.get("served_by"))] = served.get(str(p.get("served_by")), 0) + 1
    seconds = [float(p.get("seconds") or 0.0) for p in answered]
    return {
        "status": STATUS,
        "model": model,
        "settings": dict(settings or {}),
        "items": len(items),
        "answered": len(answered),
        "missing": len(items) - len(answered),
        "groups": table,
        "usage": {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "output_tokens_per_item": tokens_out / len(answered) if answered else None,
            "cost_usd": cost,
            "stop_reasons": stops,
            "served_by": served,
            "median_seconds": float(np.median(seconds)) if seconds else None,
        },
    }


def graded_rows(
    items: Sequence[Mapping[str, Any]], predictions: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """One line per item for error analysis: grades, references and the answer's last line."""
    outputs = {i: str(p.get("output_text") or "") for i, p in predictions.items()}
    model = grades(items, outputs)
    naive = grades(items, baseline_outputs(items, "naive"))
    context = grades(items, baseline_outputs(items, "context"))
    fidelity = _fidelity(items, outputs)
    rows = []
    for j, item in enumerate(items):
        text = outputs.get(item["id"], "")
        lines = [line for line in text.strip().splitlines() if line.strip()]
        rows.append(
            {
                "id": item["id"],
                "group": _group(item),
                "trap": bool(item.get("trap")),
                "grade": model[j],
                "naive_grade": naive[j],
                "context_grade": context[j],
                "context_fidelity": fidelity[j],
                "reference": item.get("reference_answer"),
                "context_answer": item.get("context_answer"),
                "naive_answer": item.get("naive_answer"),
                "tolerance": item.get("tolerance"),
                "last_line": lines[-1][:300] if lines else None,
            }
        )
    return rows


def estimate(
    items: Sequence[Mapping[str, Any]],
    output_tokens: float,
    price_in: float,
    price_out: float,
) -> dict[str, Any]:
    """Rough cost before running: about 4 characters per input token."""
    chars = sum(len(str(m.get("content", ""))) for i in items for m in i["messages"])
    tokens_in = chars / 4.0
    tokens_out = output_tokens * len(items)
    return {
        "items": len(items),
        "input_tokens": round(tokens_in),
        "output_tokens_assumed": round(tokens_out),
        "cost_usd": round((tokens_in * price_in + tokens_out * price_out) / 1e6, 2),
    }


def _fmt(x: Any, digits: int = 3) -> str:
    if x is None:
        return "—"
    if isinstance(x, float):
        return "nan" if x != x else f"{x:.{digits}f}"
    return str(x)


def render_report(rep: Mapping[str, Any]) -> str:
    """Report in French (markdown)."""
    lines = [
        f"# Évaluation — {rep['model']}",
        "",
        f"Statut : {rep['status']}. Items : {rep['items']}, réponses : {rep['answered']}, "
        f"manquantes : {rep['missing']} (comptées 0).",
        f"Réglages : {json.dumps(rep['settings'], ensure_ascii=False)}",
        "",
        "Note moyenne (0–1) par groupe. IC95 : bootstrap sur les items. « contexte » = ce que "
        "les lignes affichées permettent avec le graphe déclaré (plafond du prompt seul). "
        "« fidélité » = réponses numériques notées contre la réponse du contexte.",
        "",
        "| groupe | n | modèle | IC95 | naïf | défaut | contexte | modèle − naïf | "
        "modèle − contexte | fidélité contexte |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, row in rep["groups"].items():
        m = row["model"]
        fid = row["context_fidelity"]
        dn, dc = row["minus_naive"], row["minus_context"]
        lines.append(
            f"| {name} | {m['n']} | {_fmt(m['mean'])} | "
            f"[{_fmt(m['ci95'][0], 2)}, {_fmt(m['ci95'][1], 2)}] | {_fmt(row['naive'])} | "
            f"{_fmt(row['default'])} | {_fmt(row['context'])} | {_fmt(dn['mean'])} "
            f"[{_fmt(dn['ci95'][0], 2)}, {_fmt(dn['ci95'][1], 2)}] | {_fmt(dc['mean'])} "
            f"[{_fmt(dc['ci95'][0], 2)}, {_fmt(dc['ci95'][1], 2)}] | "
            f"{_fmt(fid['mean']) if fid else '—'} |"
        )
    u = rep["usage"]
    lines += [
        "",
        f"Jetons : entrée {u['input_tokens']}, sortie {u['output_tokens']} "
        f"({_fmt(u['output_tokens_per_item'], 0)} par item). Coût : "
        f"{_fmt(u['cost_usd'], 2)} USD. Temps médian : {_fmt(u['median_seconds'], 1)} s.",
        f"Fins de réponse : {json.dumps(u['stop_reasons'])}. Servi par : "
        f"{json.dumps(u['served_by'])}.",
        "",
        "Limites : données synthétiques ; la vérité est celle du jumeau ; les décisions ne "
        "donnent aucun effet dans le prompt (elles mesurent des a priori, pas une inférence).",
    ]
    return "\n".join(lines) + "\n"
