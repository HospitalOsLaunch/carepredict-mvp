"""Offline comparison of single and joint plans with as-of reliability holds."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch

from hospitalos.latent_world.regime import frontier
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts import selection_risk as risk
from scripts import shift14_monitor as monitor
from scripts.adaptive_replay import read
from scripts.intrashift_mixture import mass, quantiles
from scripts.intrashift_stream import Stream
from scripts.latent_pretraining import dump
from scripts.latent_regime import Models
from scripts.replay_intrashift import Observation, replay
from scripts.selection_pool import snapshot
from scripts.selection_snapshots import sha
from scripts.shift14_cache import HORIZONS, Arrays, sources
from scripts.shift14_plans import actions, menu, simulate_menu

Row = dict[str, Any]
GROUPS = ("single", "joint")
VERSION = "paired-regime-combinations-v1"


def code() -> dict[str, str]:
    return sources(
        "adaptive_replay",
        "selection_risk",
        "shift14_monitor",
        "shift14_decision",
        "shift14_experiment",
    )


def labels(req: ScenarioRequest) -> dict[str, str]:
    result = {"no_op": "Maintien"}
    actions_for = actions(req)
    for p in menu(req):
        if p.name not in result and len(actions_for[p.name]) == 1:
            if p.priority is not None:
                result[p.name] = f"Priorité transport · {p.priority}"
            elif p.cleaning is not None:
                result[p.name] = f"Priorité bionettoyage · {p.cleaning.unit_id}"
            else:
                result[p.name] = "Renfort infirmier · " + ", ".join(
                    f"{m.source} → {m.target} ({m.fte:g} ETP, "
                    f"+{m.start_min:g} à +{m.end_min:g} min)"
                    for m in p.moves
                )
    return result


def weights(info: Row, h: str) -> Array:
    if h not in HORIZONS:
        raise ValueError("Unknown horizon")
    if h == "H4" or info["cold_start"]:
        return np.asarray([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    return mass(info["linear"]["posterior"])


def forecast(req: ScenarioRequest, waits: Array, w: Array) -> Row:
    names = [p.name for p in menu(req)]
    units = [u.id for u in req.origin.wards]
    if waits.shape != (7, 32, len(names), 3) or not np.isfinite(waits).all() or (waits < 0).any():
        raise ValueError("Invalid paired waits")
    positive = w > 0
    p = mass(w.tolist())[positive]
    x = waits[positive]
    total = x.sum(-1)
    change = x - x[:, :, :1]
    gain = total[:, :, :1] - total
    loss = change.max(-1) > risk.LOSS_MINUTES

    def mean(v: Array) -> Array:
        return np.asarray(np.tensordot(p, v.mean(1), axes=1))

    def probability(v: Any) -> list[Any]:
        return list(mean(np.asarray(v, dtype=float)).clip(0, 1).tolist())

    costs = mean(x)
    limits = np.array([req.thresholds[u].max_added_wait_patient_minutes for u in units])
    tolerances = np.array([req.thresholds[u].max_wait_exceedance_probability for u in units])
    exceed = np.asarray(probability(change > limits))
    flags = (mean(change) > limits) | (exceed > tolerances)
    q = quantiles(total, p)
    g = quantiles(gain, p)
    return {
        "plans": names,
        "unit_ids": units,
        "predicted_by_unit": costs.tolist(),
        "choice": names[int(costs.sum(1).argmin())],
        "pareto": frontier(names, costs),
        "flagged": flags.any(1).tolist(),
        "flagged_by_unit": flags.tolist(),
        "probability_above_limit": exceed.tolist(),
        "total_p10": q[0].tolist(),
        "total_p90": q[2].tolist(),
        "gain_p10": g[0].tolist(),
        "gain_p90": g[2].tolist(),
        "p_gain": probability(gain > 0),
        "p_loss60": probability(loss),
        "p_worse": probability(change > 0),
        "p_success": probability((gain > 0) & ~loss),
    }


def subset(f: Row, parts: dict[str, list[str]], group: str) -> tuple[list[int], Row]:
    """Calibrate disjoint alternative families. Both use the same maintenance reference."""
    if group not in GROUPS or f["plans"][0] != "no_op" or parts["no_op"]:
        raise ValueError("Invalid menu partition")
    ids = [0] + [
        j for j, n in enumerate(f["plans"]) if j and (len(parts[n]) == 1) == (group == "single")
    ]
    fields = (
        "plans",
        "predicted_by_unit",
        "flagged",
        "total_p10",
        "total_p90",
        "gain_p10",
        "gain_p90",
        *risk.RISKS,
    )
    out = {k: [f[k][j] for j in ids] for k in fields}
    j = int(np.asarray(out["predicted_by_unit"]).sum(1).argmin())
    return ids, {**out, "unit_ids": f["unit_ids"], "choice": out["plans"][j]}


def calibrate(f: Row, parts: dict[str, list[str]], maps: Row) -> Row:
    # Intervals fitted for a group's top-ranked plan would not apply to a
    # risk-screened choice. Publish only the four event probability maps.
    result = {k: [None] * len(f["plans"]) for k in risk.RISKS}
    for group in GROUPS:
        ids, sub = subset(f, parts, group)
        if len(ids) == 1:
            continue
        pred = risk.apply(maps[group], sub)
        for k in risk.RISKS:
            for j, value in zip(ids, pred[k], strict=True):
                result[k][j] = value
    if any(any(v is None for v in values) for values in result.values()):
        raise ValueError("Missing menu calibration")
    return result


def screen(f: Row, cal: Row, parts: dict[str, list[str]]) -> dict[str, str]:
    names = f["plans"]
    costs = np.asarray(f["predicted_by_unit"]).sum(1)
    if names[0] != "no_op" or not np.isfinite(costs).all():
        raise ValueError("Invalid plan comparison")
    ranked = sorted(
        (
            j
            for j in range(1, len(names))
            if costs[j] < costs[0]
            and cal["p_success"][j] >= risk.MIN_SUCCESS
            and cal["p_loss60"][j] <= risk.MAX_LOSS
        ),
        key=lambda j: (costs[j], len(parts[names[j]]), j),
    )
    return {
        "single": next((names[j] for j in ranked if len(parts[names[j]]) == 1), "no_op"),
        "combined": names[ranked[0]] if ranked else "no_op",
    }


def align_aliases(
    names: list[str], parts: dict[str, list[str]], waits: Array, w: Array, cal: Row
) -> dict[str, str]:
    """A redundant action cannot earn eligibility by changing calibration family."""
    singles: dict[bytes, int] = {}
    aliases = {}
    values = waits[w > 0]
    for j, name in enumerate(names):
        if not j:
            continue
        token = values[:, :, j].tobytes()
        if len(parts[name]) == 1:
            singles.setdefault(token, j)
        elif token in singles:
            i = singles[token]
            aliases[name] = names[i]
            for k in risk.RISKS:
                cal[k][j] = cal[k][i]
    return aliases


def compensation(f: Row, c: Row, parts: dict[str, list[str]], aliases: dict[str, str]) -> Row:
    """Search for local relief even when the minimum-total plan shifts a burden."""
    names = f["plans"]
    waits = np.asarray(f["predicted_by_unit"])
    total = waits.sum(1)
    harm = (waits - waits[0]).max(1).clip(min=0)
    ref = min((i for i, n in enumerate(names) if len(parts[n]) <= 1), key=lambda i: total[i])
    ids = sorted(
        (
            i
            for i, n in enumerate(names)
            if len(parts[n]) > 1
            and n not in aliases
            and total[i] < total[0]
            and harm[i] < harm[ref]
        ),
        key=lambda i: (harm[i], total[i], len(parts[names[i]]), i),
    )
    eligible = [
        names[i]
        for i in ids
        if c["p_success"][i] >= risk.MIN_SUCCESS and c["p_loss60"][i] <= risk.MAX_LOSS
    ]
    return {
        "reference": names[ref],
        "candidates": [names[i] for i in ids],
        "eligible": eligible,
        "alternative": eligible[0] if eligible else None,
    }


def observe(stream: Stream, req: ScenarioRequest) -> tuple[Row, Row]:
    before = stream.db.execute("PRAGMA data_version").fetchone()
    info = snapshot(req, stream)
    signal = monitor.signals(stream, req)
    if before != stream.db.execute("PRAGMA data_version").fetchone():
        raise ValueError("Concurrent update during decision")
    return info, signal


def validate(cal: Row, models: Models, req: ScenarioRequest) -> None:
    if (
        cal["version"] != VERSION
        or cal["scope"] != "synthetic_development"
        or cal["bundle"] != models.key
        or cal["sources"] != code()
        or cal["monitor"]["bundle"] != models.key
        or req.origin.at < datetime.fromisoformat(cal["available_at"])
        or len(req.origin.wards) != 3
        or req.samples != 32
        or req.horizon_hours != 8
    ):
        raise ValueError("Incompatible or unavailable calibration")


def compare(req: ScenarioRequest, info: Row, signal: Row, arrays: Arrays, cal: Row) -> Row:
    if (
        info["request_sha256"] != sha(req.model_dump_json().encode())
        or any(signal[k] != info[k] for k in ("site", "at", "bundle"))
        or cal["bundle"] != info["bundle"]
        or req.origin.at < datetime.fromisoformat(cal["available_at"])
    ):
        raise ValueError("Mismatched evidence or decision time")
    state = monitor.assess(cal["monitor"], signal)
    parts = actions(req)
    blocks = {}
    for h in HORIZONS:
        w = weights(info, h)
        f = forecast(req, arrays[h], w)
        c = calibrate(f, parts, cal["risk"][h])
        aliases = align_aliases(f["plans"], parts, arrays[h], w, c)
        proposed = screen(f, c, parts)
        shared = calibrate(f, parts, dict.fromkeys(GROUPS, cal["risk"][h]["single"]))
        common = screen(f, shared, parts)
        if proposed["combined"] in aliases or common["single"] != proposed["single"]:
            raise ValueError("Inconsistent comparison of equivalent actions")
        blocks[h] = {
            "weights": w.tolist(),
            "forecast": f,
            "calibrated": c,
            "screen": proposed,
            "aliases": aliases,
            "common_screen": common["combined"],
            "compensation": compensation(f, c, parts, aliases),
            "review": "no_op" if state["withhold"] else proposed["combined"],
        }
    return {
        "snapshot": info,
        "monitor": state,
        "actions": parts,
        "labels": labels(req),
        "selected_plan": "no_op",
        "horizons": blocks,
    }


def tradeoff(f: Row, parts: dict[str, list[str]], name: str | None, reference: str) -> Row | None:
    """Decompose a simulated proposal without assuming its actions add up."""
    if name is None or name == "no_op":
        return None
    names = f["plans"]
    j = names.index(name)
    costs = np.asarray(f["predicted_by_unit"])
    changes = costs - costs[0]
    direct = changes[[names.index(n) for n in parts[name]]].sum(0)
    return {
        "plan": name,
        "reference": reference,
        "unit_ids": f["unit_ids"],
        "alerts": f["flagged_by_unit"][j],
        "change_vs_maintenance": changes[j].tolist(),
        "change_vs_reference": (costs[j] - costs[names.index(reference)]).tolist(),
        "joint_minus_sum_of_individual_changes": (changes[j] - direct).tolist(),
    }


def present(row: Row, arrays: Arrays) -> Row:
    """Hide suspended probabilities, including those in nested fields."""
    result: Row = {k: row[k] for k in ("monitor", "actions", "labels", "selected_plan")}
    result.update(
        scope="synthetic_development", G2="NO_GO", recommendation_status="comparison_only"
    )
    blocks = {}
    held = row["monitor"]["withhold"]
    for h, b in row["horizons"].items():
        f = b["forecast"]
        j = f["plans"].index(b["review"])
        if held and j != 0:
            raise ValueError("Review must be withheld")
        # Keep numerical expectations as explicitly unsupported diagnostics.
        # Original mandatory flags survive even when estimates are withheld.
        steps = 8 if h == "H4" else 16
        means = np.tensordot(b["weights"], arrays["means"][:, :, :steps], axes=1)
        reference = b["compensation"]["reference"]
        alternative = None if held else b["compensation"]["alternative"]
        blocks[h] = {
            "review_effects": tradeoff(f, row["actions"], b["review"], reference),
            "compensation_effects": tradeoff(f, row["actions"], alternative, reference),
            "status": "withheld" if held else "comparison_only",
            "review": b["review"],
            "compensation_for_review": None if held else b["compensation"]["alternative"],
            "comparison_single": b["compensation"]["reference"],
            "equivalent_waits": b["aliases"],
            "requires_human_review": bool(j or (not held and b["compensation"]["alternative"])),
            "review_unit_alerts": f["flagged_by_unit"][j],
            "plans": f["plans"],
            "unit_ids": f["unit_ids"],
            "flagged": f["flagged"],
            "flagged_by_unit": f["flagged_by_unit"],
            "diagnostic_mean_wait": f["predicted_by_unit"],
            "diagnostic_mean_trajectory": means.tolist(),
            "probabilities": None if held else b["calibrated"],
        }
    result["horizons"] = blocks
    return result


def issue(models: Models, ledger: Path, req: ScenarioRequest, calibration: Path) -> Row:
    cal = read(calibration)
    validate(cal, models, req)
    with closing(Stream(ledger, models)) as stream:
        info, signal = observe(stream, req)
    arrays = simulate_menu(req, models)
    report = present(compare(req, info, signal, arrays, cal), arrays)
    report["calibration_sha256"] = sha(dump(cal))
    report["request_sha256"] = info["request_sha256"]
    report["evidence_sha256"] = info["evidence_sha256"]
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("models", "ledger", "request"):
        parser.add_argument("--" + name, type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--observe", type=Path)
    action.add_argument("--calibration", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(1)
    models = Models.open(args.models)
    req = ScenarioRequest.model_validate_json(args.request.read_bytes())
    if args.observe:
        output = replay(
            models, args.ledger, req, Observation.model_validate_json(args.observe.read_bytes())
        )
    else:
        output = issue(models, args.ledger, req, args.calibration)
    print(dump(output).decode(), end="")
