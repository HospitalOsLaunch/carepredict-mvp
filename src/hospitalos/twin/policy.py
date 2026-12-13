"""Policies over twin states: usual practice, hand-written rules and a linear softmax policy.

The softmax policy shares one weight vector per action type across units, so it applies
to sites with a different number of units. It needs no twin at decision time, and its
features only use quantities observable at decision time (see `env`): no remaining length
of stay, no remaining downstream delay, no true downstream need, no exogenous draw. The
downstream-request features and rules scale elapsed stays by the unit clinical medians the
episode carries, computed on past data only.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from .env import ACTION_TYPES, DigitalTwin, Policy, TwinState

PolicyFactory = Callable[[DigitalTwin], Policy]
POLICY_SCHEMA = "HOSPITALOS_TWIN_POLICY_2"

FEATURES = (
    "occupation",
    "lits_libres",
    "sortants_en_attente",
    "attente_aval_ecoulee_max",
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
    "sortants_x_file",
    "aval_x_file",
    "file_demandee_x_sature",
    "demandables",
    "ecoule_max_sur_mediane",
    "budget_demandes",
)


def unit_medians(twin: DigitalTwin) -> tuple[float, ...]:
    """Clinical median per unit carried by the episode (past data only)."""
    medians = twin.episode.clinical_median_h
    if len(medians) != twin.U:
        raise ValueError("the episode carries no unit clinical medians from past data")
    return medians


def request_ratio(twin: DigitalTwin, state: TwinState, unit: int) -> float | None:
    """Elapsed stay of the patient `demander_aval(unit)` would target, over the unit clinical
    median (None without an eligible patient). Observable quantities only."""
    patient = twin.request_candidate(state, unit)
    if patient is None:
        return None
    return (state.t - patient.admitted_h) / unit_medians(twin)[unit]


def features(twin: DigitalTwin, state: TwinState) -> NDArray[np.float64]:
    """Action features psi(s, a): one row per action, row 0 (no action) is zero."""
    cfg = twin.config
    U = twin.U
    medians = unit_medians(twin)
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
        cleared = [
            p.cleared_h for p in state.units[u] if not p.expedited and p.cleared_h is not None
        ]
        near = len(cleared) / cap
        longest = max((state.t - h for h in cleared), default=0) / 72.0
        req = requested[u] / cap
        eligible = twin.request_eligible(state, u)
        oldest = max((state.t - p.admitted_h for p in eligible), default=0)
        request = [
            len(eligible) / cap,
            oldest / medians[u],
            state.request_budget / max(cfg.request_budget_per_day, 1),
        ]
        unit = [
            len(state.units[u]) / cap,
            free,
            near,
            longest,
            req,
            float(sum(1 for v, _ in state.surge if v == u)),
        ]
        q = shared[0]
        interactions = [free * q, near * q, longest * q, req * (1.0 - min(free * 10, 1.0))]
        row = unit + shared + interactions + request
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

    def greedy(self, twin: DigitalTwin) -> Policy:
        kinds = action_types(twin)

        def act(state: TwinState) -> int:
            logits = self.logits(features(twin, state), kinds)
            return int(np.argmax(np.where(twin.mask(state), logits, -np.inf)))

        return act

    def sampler(self, twin: DigitalTwin, rng: np.random.Generator) -> Policy:
        def act(state: TwinState) -> int:
            return int(rng.choice(twin.n_actions, p=self.probabilities(twin, state)))

        return act

    def to_json(self) -> dict[str, object]:
        return {
            "schema": POLICY_SCHEMA,
            "action_types": list(ACTION_TYPES),
            "features": list(FEATURES),
            "theta": self.theta.round(6).tolist(),
        }

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1) + "\n")

    @classmethod
    def load(cls, path: Path) -> SoftmaxPolicy:
        payload = json.loads(path.read_text())
        if (
            payload.get("schema") != POLICY_SCHEMA
            or payload.get("action_types") != list(ACTION_TYPES)
            or payload.get("features") != list(FEATURES)
        ):
            raise ValueError("policy schema, actions or features do not match this version")
        return cls(np.asarray(payload["theta"], dtype=np.float64))


def expert_rule(twin: DigitalTwin) -> Policy:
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


def _early_hosting(twin: DigitalTwin, state: TwinState, threshold_h: int) -> int:
    """Host the head of the queue in the freest other unit once it has waited threshold_h."""
    if not state.queue or state.queue[0].waited < threshold_h:
        return 0
    head = state.queue[0]
    options = [(twin.free_beds(state, u), -u) for u in range(twin.U) if u != head.unit_req]
    free, neg_unit = max(options, default=(0, 0))
    action = twin.encode("heberger", -neg_unit)
    return action if free > 0 and twin.mask(state)[action] else 0


def hosting_rule(threshold_h: int) -> PolicyFactory:
    """One-parameter baseline: host earlier than usual practice."""

    def factory(twin: DigitalTwin) -> Policy:
        return lambda state: _early_hosting(twin, state, threshold_h)

    return factory


def hosting_and_downstream_rule(threshold_h: int) -> PolicyFactory:
    """Two-lever baseline: expedite downstream for the most requested full unit when patients
    wait, otherwise host early."""

    def factory(twin: DigitalTwin) -> Policy:
        expedite = expert_rule(twin)

        def act(state: TwinState) -> int:
            action = expedite(state)
            return action if action else _early_hosting(twin, state, threshold_h)

        return act

    return factory


def _early_request(twin: DigitalTwin, state: TwinState, fraction: float) -> int:
    """Request downstream care in the unit whose eligible patient has the largest elapsed
    stay over the unit clinical median, once that ratio reaches `fraction`."""
    best: tuple[float, int] | None = None
    for u in range(twin.U):
        ratio = request_ratio(twin, state, u)
        if ratio is not None and (best is None or ratio > best[0]):
            best = (ratio, u)
    if best is None or best[0] < fraction:
        return 0
    action = twin.encode("demander_aval", best[1])
    return action if twin.mask(state)[action] else 0


def request_rule(fraction: float) -> PolicyFactory:
    """One-parameter baseline of bench v2: early downstream request at a fraction of the
    unit clinical median for patients predicted to need downstream care."""

    def factory(twin: DigitalTwin) -> Policy:
        return lambda state: _early_request(twin, state, fraction)

    return factory


def combined_rule(threshold_h: int, fraction: float) -> PolicyFactory:
    """Two-parameter baseline of bench v2: early downstream request when `request_rule`
    fires, otherwise early hosting as in `hosting_rule`."""

    def factory(twin: DigitalTwin) -> Policy:
        def act(state: TwinState) -> int:
            action = _early_request(twin, state, fraction)
            return action if action else _early_hosting(twin, state, threshold_h)

        return act

    return factory
