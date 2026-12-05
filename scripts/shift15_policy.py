"""Offline decisions. Only the observed prefix of the active branch enters review."""

from __future__ import annotations

from typing import Any

import numpy as np

from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array
from scripts.latent_resource_training_data import Plan
from scripts.selection_risk import LOSS_MINUTES, MAX_LOSS, MIN_SUCCESS
from scripts.shift15_menu import menu, root, start
from scripts.shift15_paths import check_prefix

Row = dict[str, Any]
REGIMES = ("stable", "neutral", "reversed")
STOCKS = (0, 1, 2, 6)


def label(p: Plan) -> str:
    parts = []
    if p.priority:
        parts.append("Transport " + p.priority)
    if p.cleaning:
        parts.append("Nettoyage " + p.cleaning.unit_id)
    for m in p.moves:
        parts.append(
            f"Renfort {m.source} → {m.target}, {m.fte:g} ETP [{m.start_min}–{m.end_min} min]"
        )
    return " + ".join(parts) or "Maintien"


def costs(paths: Array, end: int) -> Array:
    # The identical 15 * initial queue term cancels in all paired differences.
    q = paths[..., :end, :, 0]
    return np.asarray(30 * q.sum(axis=-2) - 15 * q[..., -1, :])


def neighbors(predicted: Array, observed: Array) -> np.ndarray[Any, np.dtype[np.int64]]:
    """Standardize each completed stock cell separately within each regime."""
    scale = np.maximum(1, predicted.std(axis=1, keepdims=True))
    dist = np.square((predicted - observed) / scale).sum(axis=(2, 3, 4))
    return np.asarray(np.argsort(dist, axis=1, kind="stable")[:, :16], dtype=np.int64)


class Planner:
    """One fixed origin. No evaluator outcomes or hidden regime supplied."""

    def __init__(self, req: ScenarioRequest, paths: Array):
        self.plans = menu(req)
        if (
            paths.shape != (3, 32, len(self.plans), 16, 3, 8)
            or not np.isfinite(paths).all()
            or (paths < 0).any()
        ):
            raise ValueError("Invalid forecast bank")
        check_prefix(self.plans, paths)
        self.stocks = np.take(paths, STOCKS, axis=-1)
        self.cost = {end: costs(paths, end) for end in (8, 16)}
        self.units = [u.id for u in req.origin.wards]
        self.limits = np.array(
            [req.thresholds[u].max_added_wait_patient_minutes for u in self.units]
        )
        self.tol = np.array([req.thresholds[u].max_wait_exceedance_probability for u in self.units])
        self.labels = list(map(label, self.plans))
        self.options: dict[tuple[int, int], list[int]] = {}
        self.starts = [start(req, p) for p in self.plans]
        for j, p in enumerate(self.plans[1:], 1):
            t = self.starts[j]
            k = (t, root(self.plans, p)) if t > 0 else (0, 0)
            self.options.setdefault(k, []).append(j)

    def review(
        self,
        policy: str,
        end: int,
        tick: int,
        current: int,
        observed: Array | None,
        *,
        suspended: bool = False,
    ) -> Row:
        """Return a shadow continuation. The caller carries the previous choice forward.

        observed contains exactly the completed half-hours, in STOCKS order.
        Missing data or an external hold cannot cancel an existing commitment.
        """
        if (
            policy not in ("nominal", "robust", "blind", "adaptive", "blind_first", "blind_last")
            or end not in self.cost
            or not 0 <= tick < end
            or not 0 <= current < len(self.plans)
            or (current != 0 and (not tick or self.starts[current] >= tick))
        ):
            raise ValueError("Invalid clock, policy or current commitment")

        def keep(reason: str) -> Row:
            return {
                "tick": tick,
                "index": current,
                "choice": self.labels[current],
                "reason": reason,
                "candidate": None,
                "gain": None,
                "success": None,
                "loss": None,
                "alerts": [],
            }

        if suspended:
            return keep("suspended")
        if tick and policy in ("nominal", "robust"):
            return keep("fixed")
        if self.plans[current].moves:
            return keep("committed")
        if tick and (
            observed is None
            or observed.shape != (tick, 3, 4)
            or not np.isfinite(observed).all()
            or (observed < 0).any()
        ):
            return keep("missing")
        candidates = self.options.get((tick, current), [])
        if not candidates:
            return keep("no_candidate")
        table = self.cost[end]
        ids = [0, current, *candidates]
        sample = np.take(table, ids, axis=2)
        if policy == "nominal":
            sample = sample[:1]
        elif tick and policy in ("blind_first", "blind_last"):
            sample = sample[:, :16] if policy == "blind_first" else sample[:, 16:]
        elif tick and policy == "adaptive":
            assert observed is not None
            near = neighbors(self.stocks[:, :, current, :tick], observed)
            sample = sample[np.arange(3)[:, None], near]
        # regime, draw, candidate, reference (maintenance, continuation), unit
        delta = sample[:, :, 2:, None, :] - sample[:, :, None, :2, :]
        gain = -delta.sum(-1)
        loss = delta.max(-1) > LOSS_MINUTES
        means = gain.mean(1)
        success = ((gain > 0) & ~loss).mean(1)
        risk = loss.mean(1)
        g = means.min((0, 2))
        s = success.min((0, 2))
        worst_loss = risk.max((0, 2))
        ok = (g > 0) & (s >= MIN_SUCCESS) & (worst_loss <= MAX_LOSS)

        def rank(i: int) -> tuple[bool, float, int]:
            p = self.plans[candidates[i]]
            return bool(ok[i]), float(g[i]), -sum(map(bool, (p.moves, p.priority, p.cleaning)))

        i = max(range(len(candidates)), key=rank)
        flags = (delta.mean(1) > self.limits) | ((delta > self.limits).mean(1) > self.tol)
        alerts = flags[:, i].any((0, 1))
        chosen = candidates[i] if ok[i] else current
        return {
            "tick": tick,
            "index": chosen,
            "choice": self.labels[chosen],
            "reason": "selected" if ok[i] else "rejected",
            "candidate": self.labels[candidates[i]],
            "gain": float(g[i]),
            "success": float(s[i]),
            "loss": float(worst_loss[i]),
            "alerts": [u for u, a in zip(self.units, alerts, strict=True) if a],
            "regimes": {
                name: {
                    "gain": float(means[k, i].min()),
                    "success": float(success[k, i].min()),
                    "loss": float(risk[k, i].max()),
                }
                for k, name in enumerate(REGIMES[: len(sample)])
            },
        }
