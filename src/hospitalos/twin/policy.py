"""Policies over twin states: usual practice, an expert rule and a linear softmax policy.

The softmax policy shares one weight vector per action type across units, so it applies
to sites with a different number of units. It needs no twin at decision time.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .env import ACTION_TYPES, DigitalTwin, TwinState

FEATURES = (
    "occupation",
    "lits_libres",
    "candidats_aval",
    "attente_aval_max",
    "file_demandee",
    "lits_supplementaires",
    "file_totale",
    "attente_max",
    "budget",
    "lits_supp_total",
    "heure_sin",
    "heure_cos",
    "week_end",
    "biais",
    "libres_x_file",
    "candidats_x_file",
    "aval_x_file",
    "file_demandee_x_sature",
)


def features(twin: DigitalTwin, state: TwinState) -> NDArray[np.float64]:
    """Action features psi(s, a): one row per action, row 0 (no action) is zero."""
    cfg = twin.config
    U = twin.U
    queue = len(state.queue)
    hour = state.t % 24
    shared = [
        queue / 10.0,
        max((p.waited for p in state.queue), default=0) / 12.0,
        state.budget / max(cfg.expedite_budget_per_day, 1),
        len(state.surge) / max(cfg.surge_max, 1),
        math.sin(2 * math.pi * hour / 24),
        math.cos(2 * math.pi * hour / 24),
        float((state.t // 24) % 7 >= 5),
        1.0,
    ]
    requested = [0] * U
    for p in state.queue:
        requested[p.unit_req] += 1
    rows = np.zeros((twin.n_actions, len(FEATURES)))
    t = min(state.t, twin.episode.hours - 1)
    for u in range(U):
        cap = float(max(twin.episode.capacity[u, t], 1))
        free = max(twin.free_beds(state, u), 0) / cap
        candidates = [
            p
            for p in state.units[u]
            if not p.expedited and p.aval_left > 0 and p.clinical_left <= cfg.expedite_window_h
        ]
        near = len(candidates) / cap
        longest = max((p.aval_left for p in candidates), default=0) / 72.0
        req = requested[u] / cap
        unit = [
            len(state.units[u]) / cap,
            free,
            near,
            longest,
            req,
            float(sum(1 for v, _ in state.surge if v == u)),
        ]
        q = shared[0]
        row = unit + shared + [free * q, near * q, longest * q, req * (1.0 - min(free * 10, 1.0))]
        for kind in ACTION_TYPES:
            rows[twin.encode(kind, u)] = row
    return rows


def action_types(twin: DigitalTwin) -> NDArray[np.int64]:
    """Parameter block of each action; -1 for the no-action reference."""
    kinds = np.full(twin.n_actions, -1, dtype=np.int64)
    for a in range(1, twin.n_actions):
        decoded = twin.decode(a)
        assert decoded is not None
        kinds[a] = ACTION_TYPES.index(decoded[0])
    return kinds


def masked_softmax(logits: NDArray[np.float64], mask: NDArray[np.bool_]) -> NDArray[np.float64]:
    z = np.where(mask, logits, -np.inf)
    z = z - z[mask].max()
    e = np.where(mask, np.exp(z), 0.0)
    out: NDArray[np.float64] = e / e.sum()
    return out


class SoftmaxPolicy:
    def __init__(self, theta: NDArray[np.float64] | None = None) -> None:
        shape = (len(ACTION_TYPES), len(FEATURES))
        self.theta = np.zeros(shape) if theta is None else np.asarray(theta, dtype=np.float64)
        if self.theta.shape != shape:
            raise ValueError("theta shape mismatch")

    def logits(self, psi: NDArray[np.float64], kinds: NDArray[np.int64]) -> NDArray[np.float64]:
        out = np.zeros(len(kinds))
        active = kinds >= 0
        out[active] = np.einsum("ad,ad->a", psi[active], self.theta[kinds[active]])
        return out

    def probabilities(self, twin: DigitalTwin, state: TwinState) -> NDArray[np.float64]:
        logits = self.logits(features(twin, state), action_types(twin))
        return masked_softmax(logits, twin.mask(state))

    def greedy(self, twin: DigitalTwin) -> Any:
        kinds = action_types(twin)

        def act(state: TwinState) -> int:
            logits = self.logits(features(twin, state), kinds)
            return int(np.argmax(np.where(twin.mask(state), logits, -np.inf)))

        return act

    def sampler(self, twin: DigitalTwin, rng: np.random.Generator) -> Any:
        def act(state: TwinState) -> int:
            return int(rng.choice(twin.n_actions, p=self.probabilities(twin, state)))

        return act

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": "HOSPITALOS_TWIN_POLICY_1",
            "action_types": list(ACTION_TYPES),
            "features": list(FEATURES),
            "theta": self.theta.round(6).tolist(),
        }

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1) + "\n")

    @classmethod
    def load(cls, path: Path) -> SoftmaxPolicy:
        payload = json.loads(path.read_text())
        if payload.get("features") != list(FEATURES):
            raise ValueError("policy features do not match this version")
        return cls(np.asarray(payload["theta"], dtype=np.float64))


def expert_rule(twin: DigitalTwin) -> Any:
    """Hand-written reference: anticipate downstream requests when beds are short."""

    def act(state: TwinState) -> int:
        mask = twin.mask(state)
        if not state.queue:
            return 0
        requested = [0] * twin.U
        for p in state.queue:
            requested[p.unit_req] += 1
        for u in sorted(range(twin.U), key=lambda v: -requested[v]):
            action = twin.encode("accelerer_aval", u)
            if requested[u] and mask[action]:
                return action
        return 0

    return act
