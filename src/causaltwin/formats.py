"""Training files in the formats used by post-training pipelines (frontier labs, open models).

From the twin's records (`export.py`, `augment.py`, `agentic.py`), `write_lab` writes, per
split (`train`, `val`, `test`, and `test_ood` for held-out scenarios):

- `sft_chat.<split>.jsonl`: `{"messages": [...]}`, plus `tools` for the episodes. From the
  causal QA, the virtual experiments, the decisions (best action) and the episodes.
- `rft.<split>.jsonl`: `{"messages", "reference_answer", "tolerance", "kind", ...}`. From
  the causal QA, the virtual experiments and the decisions (with every action's return).
- `dpo_openai.<split>.jsonl`: `{"input": {"messages"}, "preferred_output",
  "non_preferred_output"}`. From the preferences.
- `dpo_trl.<split>.jsonl`: `{"prompt", "chosen", "rejected"}` (conversational). From the
  preferences.
- `grader.json` / `grader.py`: Python grader `grade(sample, item) -> float in [0, 1]`.

SFT and DPO files hold only the provider fields; the metadata of line i is line i of the
`.meta.jsonl` sidecar (id, split, source, scenario, rung, trap, difficulty,
identification, canary). RFT items carry their metadata inline: graders read extra fields,
the model never sees them.

Splits are assigned by a hash of the record's context group, so the three questions asked
on one table, or one episode, never straddle two splits. Records are deduplicated by the
hash of their content. Every record carries a canary string, so that the test split can be
detected in a pre-training corpus.

Rationales in SFT answers are generated from the twin's computation (programmatic, not
written by a model). Field layouts follow the public conventions of the main fine-tuning
APIs and of TRL at the time of writing: check them against the provider's current
documentation before uploading.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

STATUS = "PROTOTYPE_UNVALIDATED"
SPLITS = ("train", "val", "test", "test_ood")

QA_SYSTEM = (
    "You are a causal analyst. Tell association (what the data show), intervention (what "
    "happens if we act) and counterfactual (what would have happened) apart. Reason "
    "briefly, then end with one line 'Answer: <number>'."
)
DECISION_SYSTEM = {
    "en": "You are a decision agent. Choose the levers for this period. Reason briefly, then "
    "end with the JSON object of your levers on one line.",
    "fr": "Tu es un agent de décision. Choisis les leviers de cette période. Raisonne "
    "brièvement, puis termine par l'objet JSON de tes leviers sur une ligne.",
}

GRADER_SOURCE = r"""
import json
import math
import re


def _number(text):
    hits = re.findall(r"answer\s*[:=]\s*\**\s*(-?[0-9][0-9.,]*(?:[eE][-+]?[0-9]+)?)", text, re.I)
    if not hits:
        hits = re.findall(r"-?[0-9][0-9.,]*(?:[eE][-+]?[0-9]+)?", text)
    if not hits:
        return None
    token = hits[-1].rstrip(".,")
    if "," in token and "." not in token:
        token = token.replace(",", ".")
    else:
        token = token.replace(",", "")
    try:
        value = float(token)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _levers(sample, text):
    data = sample.get("output_json")
    if isinstance(data, dict) and data:
        return data
    for tool in sample.get("output_tools") or []:
        args = (tool.get("function") or tool).get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = None
        if isinstance(args, dict):
            return args
    for match in reversed(re.findall(r"\{[^{}]*\}", text)):
        try:
            data = json.loads(match)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _same(a, b):
    if set(a) != set(b):
        return False
    for k in a:
        try:
            x, y = float(a[k]), float(b[k])
        except (TypeError, ValueError):
            return False
        if abs(x - y) > 1e-6 * (1.0 + abs(y)):
            return False
    return True


def grade(sample, item):
    text = sample.get("output_text") or ""
    if item.get("kind") == "action":
        chosen = _levers(sample, text)
        levers = None
        if chosen is not None:
            levers = dict(item.get("default_levels") or {})
            levers.update(chosen)
        lines = text.strip().splitlines()
        last = lines[-1].strip() if lines else ""
        returns = item["action_returns"]
        values = list(returns.values())
        best, worst = max(values), min(values)
        for label, value in returns.items():
            try:
                target = json.loads(label)
            except ValueError:
                target = None
            if isinstance(target, dict):
                hit = levers is not None and _same(levers, target)
            else:
                hit = last == label.strip()
            if hit:
                return 1.0 if best == worst else (value - worst) / (best - worst)
        return 0.0
    value = _number(text)
    if value is None:
        return 0.0
    reference = float(item["reference_answer"])
    tolerance = max(float(item["tolerance"]), 1e-12)
    error = abs(value - reference)
    if error <= tolerance:
        return 1.0
    return max(0.0, 1.0 - (error - tolerance) / (4.0 * tolerance))
"""


def load_grader() -> Any:
    """The grader function, executed from the same source as the exported one."""
    namespace: dict[str, Any] = {}
    exec(compile(GRADER_SOURCE, "causaltwin_grader", "exec"), namespace)  # noqa: S102
    return namespace["grade"]


def canary_for(domain: str, seed: int, fingerprint: str) -> str:
    guid = uuid.uuid5(uuid.NAMESPACE_URL, f"causaltwin:{domain}:{seed}:{fingerprint}")
    return f"CAUSALTWIN CANARY GUID {guid}"


def split_of(group: str, canary: str, val: float = 0.1, test: float = 0.1) -> str:
    u = int(hashlib.sha256(f"{canary}|{group}".encode()).hexdigest()[:12], 16) / 16**12
    if u < test:
        return "test"
    if u < test + val:
        return "val"
    return "train"


def _fmt(x: float) -> str:
    return f"{x:.6g}"


# -- rationales (programmatic) ------------------------------------------------------------------
def _qa_rationale(r: Mapping[str, Any]) -> str:
    action, outcome = r["action"], r["outcome"]
    ident = r.get("identification", {})
    kind = r["type"]
    if kind == "association":
        return (
            "This asks for an association (rung 1): it is computed on the rows shown, with no "
            f"causal assumption. The statistic of {outcome} against {action} in the sample is "
            f"{_fmt(r['answer'])}."
        )
    if kind == "intervention":
        path = "; ".join(ident.get("path", [])) or "the declared graph"
        text = (
            f"This asks for the effect of an intervention on {action} (rung 2). It goes "
            f"through {path}, identified by '{ident.get('label', '?')}'."
        )
        naive = r.get("naive_answer")
        if naive is not None:
            text += f" The association in the sample is {_fmt(naive)}"
            if r.get("trap"):
                text += (
                    ", but past decisions on "
                    f"{action} responded to other causes of {outcome}: it is confounded."
                )
            else:
                text += "."
        return text + f" The causal effect is {_fmt(r['answer'])}."
    if kind == "virtual_experiment":
        return (
            "The assignment is randomized, so the difference in means is an unbiased estimate "
            f"of the average effect: {_fmt(r['answer'])} (n = {r['n_treated']} treated, "
            f"{r['n_control']} control)."
        )
    factual = r.get("factual")
    if kind == "counterfactual_probability":
        return (
            "This is a counterfactual (rung 3) on a binary outcome: keep what the row reveals "
            "about its unobserved causes (abduction), change the action, and recompute; under "
            f"monotonicity the probability is {_fmt(r['answer'])}."
        )
    return (
        "This is a counterfactual (rung 3): infer the row's unobserved causes from what was "
        f"observed (abduction), set {action} to the alternative level (action) and recompute "
        f"{outcome} (prediction). Observed {_fmt(factual or 0.0)}; counterfactual "
        f"{_fmt(r['answer'])}."
    )


def _qa_difficulty(r: Mapping[str, Any]) -> tuple[bool, str]:
    kind = r["type"]
    if kind == "intervention":
        naive = r.get("naive_answer")
        trap = naive is not None and abs(naive - r["answer"]) > r["tolerance"]
        return trap, "hard" if trap else "medium"
    if kind == "counterfactual_probability":
        return False, "hard"
    if kind == "counterfactual":
        return False, "medium"
    return False, "easy"


def _decision_difficulty(returns: Mapping[str, float]) -> str:
    values = sorted(returns.values(), reverse=True)
    if len(values) < 2 or values[0] == values[-1]:
        return "easy"
    gap = (values[0] - values[1]) / (values[0] - values[-1])
    return "hard" if gap < 0.1 else "medium"


# -- assembly -----------------------------------------------------------------------------------
def _meta(r: Mapping[str, Any], source: str, canary: str, **extra: Any) -> dict[str, Any]:
    keep = ("id", "domain", "group", "scenario", "rung", "type", "identification", "context_source")
    out = {k: r[k] for k in keep if k in r}
    out.update(source=source, canary=canary, status=STATUS, **extra)
    return out


def _qa_items(r: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    user = f"{r['context']}\n\nQuestion: {r['question']}"
    return [{"role": "system", "content": QA_SYSTEM}, {"role": "user", "content": user}], (
        f"{_qa_rationale(r)}\nAnswer: {_fmt(r['answer'])}"
    )


def _decision_prompt(r: Mapping[str, Any], lang: str) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": DECISION_SYSTEM.get(lang, DECISION_SYSTEM["en"])},
        {"role": "user", "content": r["prompt"]},
    ]


def build_lab(
    files: Mapping[str, Sequence[Mapping[str, Any]]],
    canary: str,
    lang: str = "en",
    ood_scenarios: Sequence[str] = (),
    val: float = 0.1,
    test: float = 0.1,
) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """(record, meta) pairs per lab format, with splits and deduplication."""
    out: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {
        "sft_chat": [],
        "rft": [],
        "dpo_openai": [],
        "dpo_trl": [],
    }

    def split(r: Mapping[str, Any]) -> str:
        if r.get("scenario") in ood_scenarios:
            return "test_ood"
        return split_of(str(r.get("group", r["id"])), canary, val, test)

    numeric = [*files.get("causal_qa.jsonl", ()), *files.get("virtual_experiments.jsonl", ())]
    for r in numeric:
        trap, difficulty = _qa_difficulty(r)
        enriched = {**r, "trap": trap}
        prompt, answer = _qa_items(enriched)
        s = split(r)
        meta = _meta(r, "causal_qa", canary, split=s, trap=trap, difficulty=difficulty)
        out["sft_chat"].append(
            ({"messages": [*prompt, {"role": "assistant", "content": answer}]}, meta)
        )
        item = {
            "id": r["id"],
            "messages": prompt,
            "kind": "numeric",
            "reference_answer": r["answer"],
            "tolerance": r["tolerance"],
            "naive_answer": r.get("naive_answer"),
            "context_answer": r.get("context_answer"),
            "context_identifiable": r.get("context_identifiable"),
            **{k: v for k, v in meta.items() if k not in ("id",)},
        }
        out["rft"].append((item, meta))
    for r in files.get("sdpo_hints.jsonl", ()):
        priv = r["privileged"]
        returns = priv["counterfactual_returns"]
        default_label = str(r.get("default_action", r["actions"][0]))
        try:
            default_levels = json.loads(default_label)
        except ValueError:
            default_levels = {}
        if not isinstance(default_levels, dict):
            default_levels = {}
        s = split(r)
        difficulty = _decision_difficulty(returns)
        meta = _meta(r, "sdpo_hints", canary, split=s, trap=False, difficulty=difficulty)
        prompt = _decision_prompt(r, lang)
        best = priv["best_action"]
        out["sft_chat"].append(
            ({"messages": [*prompt, {"role": "assistant", "content": best}]}, meta)
        )
        out["rft"].append(
            (
                {
                    "id": r["id"],
                    "messages": prompt,
                    "kind": "action",
                    "reference_answer": best,
                    "tolerance": 0.0,
                    "action_returns": returns,
                    "default_levels": default_levels,
                    "default_action": default_label,
                    "horizon": priv["horizon"],
                    **{k: v for k, v in meta.items() if k not in ("id",)},
                },
                meta,
            )
        )
    for r in files.get("preferences.jsonl", ()):
        s = split(r)
        difficulty = "hard" if r.get("agreement", 1.0) < 1.0 else "medium"
        meta = _meta(
            r,
            "preferences",
            canary,
            split=s,
            trap=False,
            difficulty=difficulty,
            margin=r["margin"],
            agreement=r["agreement"],
        )
        prompt = _decision_prompt(r, lang)
        chosen = [{"role": "assistant", "content": r["chosen"]}]
        rejected = [{"role": "assistant", "content": r["rejected"]}]
        out["dpo_openai"].append(
            (
                {
                    "input": {"messages": prompt},
                    "preferred_output": chosen,
                    "non_preferred_output": rejected,
                },
                meta,
            )
        )
        out["dpo_trl"].append(({"prompt": prompt, "chosen": chosen, "rejected": rejected}, meta))
    for r in files.get("episodes_chat.jsonl", ()):
        s = split(r)
        meta = _meta(
            r,
            "episodes_chat",
            canary,
            split=s,
            trap=False,
            difficulty="medium",
            advantage_vs_default=r["advantage_vs_default"],
        )
        out["sft_chat"].append(({"messages": r["messages"], "tools": r["tools"]}, meta))
    for r in files.get("multiagent_episodes.jsonl", ()):
        meta = _meta(
            r,
            "multiagent_episodes",
            canary,
            split=split(r),
            trap=False,
            difficulty="hard",
            agent=r["agent"],
            advantage_vs_keep=r["return_team"] - r["return_team_keep"],
        )
        out["sft_chat"].append(({"messages": r["messages"]}, meta))
    for name, pairs in out.items():
        seen: set[str] = set()
        unique = []
        for record, meta in pairs:
            body = {k: v for k, v in record.items() if k in ("messages", "input", "prompt")}
            body["out"] = record.get("chosen") or record.get("preferred_output")
            h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            if h in seen:
                continue
            seen.add(h)
            meta["content_hash"] = h[:16]
            unique.append((record, meta))
        out[name] = unique
    return out


def write_lab(
    out: Path,
    lab: Mapping[str, Sequence[tuple[dict[str, Any], dict[str, Any]]]],
    canary: str,
) -> dict[str, dict[str, int]]:
    """Write every lab file per split; returns the counts."""
    out.mkdir(parents=True, exist_ok=True)
    counts: dict[str, dict[str, int]] = {}
    for name, pairs in lab.items():
        counts[name] = {}
        for split in SPLITS:
            chosen = [(r, m) for r, m in pairs if m["split"] == split]
            if not chosen:
                continue
            with (out / f"{name}.{split}.jsonl").open("w", encoding="utf-8") as h:
                for record, _ in chosen:
                    h.write(json.dumps(record, ensure_ascii=False) + "\n")
            if name != "rft":
                with (out / f"{name}.{split}.meta.jsonl").open("w", encoding="utf-8") as h:
                    for _, meta in chosen:
                        h.write(json.dumps(meta, ensure_ascii=False) + "\n")
            counts[name][split] = len(chosen)
    grader = {"type": "python", "name": "causaltwin_grader", "source": GRADER_SOURCE.strip()}
    (out / "grader.json").write_text(json.dumps(grader, indent=2))
    (out / "grader.py").write_text(
        '"""causaltwin grader: grade(sample, item) -> float in [0, 1]."""\n'
        + GRADER_SOURCE.strip()
        + "\n"
    )
    (out / "CANARY.txt").write_text(
        f"{canary}\nThese files are training/evaluation data generated by causaltwin "
        f"({STATUS}). Do not include the test splits in pre-training corpora.\n"
    )
    return counts


# -- scoring --------------------------------------------------------------------------------------
BASELINES = ("naive", "default", "context")


def baseline_outputs(items: Sequence[Mapping[str, Any]], kind: str) -> dict[str, str]:
    """Reference outputs.

    - `naive` answers rung-2 questions with the association (a model that confuses
      correlation and causation) and the rest with 0;
    - `default` answers 0;
    - `context` answers with what the rows shown allow (`context_answer`, answerability.py):
      the ceiling from the prompt alone.

    Decisions get the default action in every case."""
    if kind not in BASELINES:
        raise ValueError(f"unknown baseline {kind!r}")
    out: dict[str, str] = {}
    for item in items:
        if item.get("kind") == "action":
            out[item["id"]] = str(item["default_action"])
        elif kind == "naive" and item.get("naive_answer") is not None:
            out[item["id"]] = f"Answer: {item['naive_answer']}"
        elif kind == "context" and item.get("context_answer") is not None:
            out[item["id"]] = f"Answer: {item['context_answer']}"
        else:
            out[item["id"]] = "Answer: 0"
    return out


def grades(items: Sequence[Mapping[str, Any]], outputs: Mapping[str, str]) -> list[float | None]:
    """The grade of each item (None when its output is missing)."""
    grade = load_grader()
    out: list[float | None] = []
    for item in items:
        text = outputs.get(item["id"])
        out.append(None if text is None else float(grade({"output_text": text}, item)))
    return out


def _mean(xs: Sequence[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def score(items: Sequence[Mapping[str, Any]], outputs: Mapping[str, str]) -> dict[str, Any]:
    """Mean grade overall, by type and on trap items; missing outputs score 0. When items
    carry `context_answer`, the same means for the context baseline (the ceiling from the
    prompt alone) are reported beside them."""
    values = [0.0 if g is None else g for g in grades(items, outputs)]
    missing = sum(1 for item in items if item["id"] not in outputs)
    with_context = [i for i in items if i.get("context_answer") is not None]
    ceiling: dict[str, float | None] = {}
    if with_context:
        context = grades(items, baseline_outputs(items, "context"))
        ceiling = {i["id"]: g for i, g in zip(items, context, strict=True)}
    by: dict[str, list[float]] = {}
    by_ceiling: dict[str, list[float]] = {}
    traps: list[float] = []
    for item, value in zip(items, values, strict=True):
        key = str(item.get("type") or item.get("kind"))
        by.setdefault(key, []).append(value)
        c = ceiling.get(item["id"])
        if item.get("context_answer") is not None and c is not None:
            by_ceiling.setdefault(key, []).append(c)
        if item.get("trap"):
            traps.append(value)
    report: dict[str, Any] = {
        "items": len(items),
        "missing_outputs": missing,
        "mean": _mean(values),
        "by_type": {
            k: {"n": len(v), "mean": _mean(v), "context_ceiling": _mean(by_ceiling.get(k, []))}
            for k, v in sorted(by.items())
        },
        "trap": {"n": len(traps), "mean": _mean(traps)},
        "status": STATUS,
    }
    if with_context:
        report["context"] = {
            "items": len(with_context),
            "not_identifiable_from_context": sum(
                1 for i in with_context if i.get("context_identifiable") is False
            ),
            "ceiling_mean": _mean([ceiling[i["id"]] or 0.0 for i in with_context]),
        }
    return report
