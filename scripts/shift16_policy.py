"""Half-hour synthetic shadow policy. Decisions see observations and frozen maps only."""

from __future__ import annotations

from typing import Any

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, initial_state
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS
from scripts.shift15_policy import STOCKS, costs
from scripts.shift16_cal import apply
from scripts.shift16_menu import Menu, label
from scripts.shift16_sim import Simulator

Row = dict[str, Any]
BASE = Plan("no_op")
POLICIES = ("nearest", "restart", "wide", "calibrated")
REGIMES = ("stable", "neutral", "reversed")


def eligible(gain: float, success: float, loss: float) -> bool:
    return gain > 0 and success >= MIN_SUCCESS and loss <= MAX_LOSS


def decision(
    raw: Row, current: Plan, candidate: Plan | None, model: Row | None, *, hold: bool = False
) -> tuple[Plan, Row]:
    """Withholding a new choice never rolls back an earlier action."""
    result = {**raw, "corrected_success": None, "corrected_loss": None}
    chosen = current
    if hold:
        reason = "suspended"
        for k in ("gain", "success", "loss", "candidate", "candidate_id", "regimes"):
            result[k] = None
    elif candidate is None:
        reason = "no_candidate"
    else:
        pair: tuple[float, float] | None = (raw["success"], raw["loss"])
        if model is not None:
            if (model["end"], model["tick"]) != (raw["end"], raw["tick"]):
                raise ValueError("Wrong calibration clock")
            pair = apply(model, raw["success"], raw["loss"], raw["prior"])
            if pair is not None:
                result["corrected_success"], result["corrected_loss"] = pair
        if pair is None:
            reason = "unsupported"
        elif eligible(raw["gain"], *pair):
            reason = "selected"
            chosen = candidate
        else:
            reason = "rejected"
    return chosen, {**result, "reason": reason, "choice": label(chosen), "plan": chosen.name}


class Policy:
    def __init__(self, req: ScenarioRequest, models: Models):
        self.menu = Menu(req)
        self.sim = Simulator(req, models)
        self.units = [w.id for w in req.origin.wards]
        self.limit = np.array(
            [req.thresholds[u].max_added_wait_patient_minutes for u in self.units]
        )
        self.tol = np.array([req.thresholds[u].max_wait_exceedance_probability for u in self.units])
        self.initial = np.column_stack(
            (
                initial_state(req),
                [
                    sum(j.unit_id == u for j in req.bed_turnover.jobs) if req.bed_turnover else 0
                    for u in self.units
                ],
            )
        )
        self.bank: dict[tuple[Plan, int], Array] = {}
        self.cache: dict[tuple[Plan, bytes, bool], dict[int, Array]] = {}

    def _deltas(self, current: Plan, prefix: Array, near: bool) -> dict[int, Array]:
        t = len(prefix)
        key = (current, prefix.tobytes(), near)
        if key not in self.cache:
            plans = self.menu.options(current, t, not near)
            if near:
                k = (current, t)
                if k not in self.bank:
                    self.bank[k] = self.sim.paths(plans, prefix[:0])
                frozen = self.bank[k]
                pred = np.take(frozen[:, :, 0, :t], STOCKS, axis=-1)
                obs = np.take(prefix, STOCKS, axis=-1)
                distance = np.square((pred - obs) / np.maximum(1, pred.std(1, keepdims=True))).sum(
                    (2, 3, 4)
                )
                ix = np.argsort(distance, axis=1, kind="stable")[:, :8]
                paths = frozen[np.arange(3)[:, None], ix]
            else:
                paths = self.sim.paths(plans, prefix)
            if not np.array_equal(
                paths[:, :, :, :t], np.broadcast_to(paths[:, :, :1, :t], paths[:, :, :, :t].shape)
            ):
                raise ValueError("An addition altered the simulated past")
            if not near and not np.array_equal(
                paths[:, :, :, :t], np.broadcast_to(prefix, paths[:, :, :, :t].shape)
            ):
                raise ValueError("Restart did not preserve observations")
            scores = {}
            for end in (8, 16):
                if t < end:
                    value = costs(paths, end)
                    scores[end] = value[:, :, 1:] - value[:, :, :1]
            self.cache[key] = scores
        return self.cache[key]

    def nominate(
        self, policy: str, end: int, current: Plan, prefix: Array, prior: int
    ) -> tuple[Plan | None, Row]:
        prefix = np.asarray(prefix, dtype=float)
        t = len(prefix)
        if (
            policy not in POLICIES
            or end not in (8, 16)
            or t >= end
            or prefix.shape != (t, 3, 8)
            or not np.isfinite(prefix).all()
        ):
            raise ValueError("Invalid policy, clock or incomplete observations")
        options = self.menu.options(current, t, policy in ("wide", "calibrated"))
        observed = np.take(prefix[-1], STOCKS, axis=-1) if t else self.initial
        base: Row = {
            "tick": t,
            "end": end,
            "prior": prior,
            "observed": observed.tolist(),
            "before": current.name,
        }
        if len(options) == 1:
            return None, {
                **base,
                "candidate": None,
                "gain": None,
                "success": None,
                "loss": None,
                "alerts": [],
            }
        near = policy == "nearest" and t > 0
        delta = self._deltas(current, prefix, near)[end][:, :, : len(options) - 1]
        gains = -delta.sum(-1)
        bad = delta.max(-1) > LOSS_MINUTES
        g = gains.mean(1)
        s = ((gains > 0) & ~bad).mean(1)
        harm = bad.mean(1)
        lower, win, loss = g.min(0), s.min(0), harm.max(0)
        ok = (lower > 0) & (win >= MIN_SUCCESS) & (loss <= MAX_LOSS)
        i = int(np.argmax(np.where(ok, lower, -np.inf) if ok.any() else lower))
        p = options[i + 1]
        flags = (
            (delta[:, :, i].mean(1) > self.limit)
            | ((delta[:, :, i] > self.limit).mean(1) > self.tol)
        ).any(0)
        return p, {
            **base,
            "candidate": label(p),
            "candidate_id": p.name,
            "gain": float(lower[i]),
            "success": float(win[i]),
            "loss": float(loss[i]),
            "n_options": len(options),
            "alerts": [u for u, b in zip(self.units, flags, strict=True) if b],
            "regimes": {
                r: {
                    "gain": float(g[k, i]),
                    "success": float(s[k, i]),
                    "loss": float(harm[k, i]),
                    "delta": delta[k, :, i].mean(0).tolist(),
                }
                for k, r in enumerate(REGIMES)
            },
        }


def outlook(step: Row, model: Row) -> Row:
    """Prospective effect of this and later decisions versus unchanged commitments."""
    if (model["end"], model["tick"]) != (step["end"], step["tick"]):
        raise ValueError("Wrong outlook clock")
    s, harm = (step["success"], step["loss"]) if step["reason"] == "selected" else (0.0, 0.0)
    pair = (0.0, 0.0) if step["locked"] else apply(model, s, harm, step["prior"])
    return {
        "success": s,
        "loss": harm,
        "corrected_success": pair[0] if pair else None,
        "corrected_loss": pair[1] if pair else None,
    }
