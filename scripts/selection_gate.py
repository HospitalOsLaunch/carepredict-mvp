"""Learn horizon-specific expert weights from past, paired synthetic effects only."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
from scipy.optimize import minimize  # type: ignore[import-untyped]
from scipy.special import logsumexp, softmax  # type: ignore[import-untyped]

from hospitalos.latent_world.scenarios import Array
from scripts.selection_pool import EXPERTS, FEATURES, View

Row = dict[str, Any]
ARMS = (*EXPERTS, "uniform", "fixed", "adaptive", "winner")
TEMP = 30.0
RIDGE = 0.035
CLIP = 3.0


def design(x: Array, center: Array, spread: Array) -> Array:
    if (
        x.ndim != 2
        or x.shape[1] != len(center)
        or center.shape != spread.shape
        or np.any(spread <= 0)
    ):
        raise ValueError("Invalid gate feature normalization")
    z = np.clip((x - center) / spread, -CLIP, CLIP)
    return np.column_stack((np.ones(len(x)), z))


def objective(
    theta: Array, x: Array, examples: Sequence[tuple[Array, Array]]
) -> tuple[float, Array]:
    """Cross-entropy on rankings and smooth absolute error of ward effects.

    Compare all plans at a common scale in patient-minutes. No per-action gates.
    The last expert is the reference logit. Penalize intercepts weakly.
    """
    b = theta.reshape(x.shape[1], 2)
    penalty = np.full_like(b, RIDGE)
    penalty[0] *= 0.1
    loss = float((penalty * b * b).sum() / 2)
    grad = penalty * b
    w = softmax(np.column_stack((x @ b, np.zeros(len(x)))), axis=1)
    for i, (effects, target) in enumerate(examples):
        pred = np.einsum("e,epu->pu", w[i], effects)
        logits = -pred.sum(1) / TEMP
        desired = softmax(-target.sum(1) / TEMP)
        error = (pred[1:] - target[1:]) / TEMP
        root = np.hypot(1, error)
        loss += float(logsumexp(logits) - desired @ logits + (root - 1).mean()) / len(x)
        d = np.broadcast_to(((desired - softmax(logits)) / TEMP)[:, None], pred.shape).copy()
        d[1:] += error / root / (TEMP * error.size)
        dw = np.einsum("pu,epu->e", d, effects)
        grad += np.outer(x[i], (w[i] * (dw - w[i] @ dw))[:2]) / len(x)
    return loss, grad.ravel()


def fit(rows: Sequence[tuple[View, Array]], *, adaptive: bool) -> Row:
    if not rows:
        raise ValueError("No paired training cases")
    features = np.stack([v.features for v, _ in rows])
    if features.shape != (len(rows), len(FEATURES)) or not np.isfinite(features).all():
        raise ValueError("Invalid observed context")
    if not adaptive:
        features = features[:, :0]
    center = features.mean(0)
    spread = np.maximum(features.std(0), 0.05)
    x = design(features, center, spread)
    examples = []
    for v, waits in rows:
        e = v.effects
        if (
            e.shape != (3, len(v.names), len(v.units))
            or len(v.names) < 2
            or v.names[0] != "no_op"
            or waits.ndim != 3
            or not len(waits)
            or waits.shape[1:] != e.shape[1:]
            or not np.isfinite(waits).all()
            or np.any(waits < 0)
            or not np.isfinite(e).all()
            or np.any(e[:, 0])
        ):
            raise ValueError("Invalid training menu, effects or controls")
        mean = waits.mean(0)
        examples.append((e, mean - mean[0]))
    result = minimize(
        objective,
        np.zeros(x.shape[1] * 2),
        args=(x, examples),
        jac=True,
        method="L-BFGS-B",
        options={"maxiter": 500, "gtol": 1e-8, "ftol": 1e-12},
    )
    if not result.success or not np.isfinite(result.x).all():
        raise ValueError("Expert weight optimization failed")
    return {
        "features": list(FEATURES) if adaptive else [],
        "experts": list(EXPERTS),
        "center": center.tolist(),
        "spread": spread.tolist(),
        "coef": result.x.reshape(-1, 2).tolist(),
        "loss": float(result.fun),
        "iterations": int(result.nit),
        "cases": len(rows),
        "temperature": TEMP,
        "ridge": RIDGE,
        "clip": CLIP,
    }


def explain(gate: Row, features: Array, *, adaptive: bool) -> Row:
    labels = list(FEATURES) if adaptive else []
    if (
        gate["experts"] != list(EXPERTS)
        or gate["features"] != labels
        or gate["clip"] != CLIP
        or features.shape != (len(FEATURES),)
        or not np.isfinite(features).all()
    ):
        raise ValueError("Gate contract mismatch")
    z = design(
        features[None, : len(labels)], np.asarray(gate["center"]), np.asarray(gate["spread"])
    )[0]
    coef = np.asarray(gate["coef"])
    if coef.shape != (len(z), 2) or not np.isfinite(coef).all() or not np.isfinite(z).all():
        raise ValueError("Invalid gate parameters")
    terms = z[:, None] * coef
    w = softmax(np.r_[terms.sum(0), 0.0])
    return {
        "weights": w.tolist(),
        "reference_logit": EXPERTS[2],
        "terms": dict(zip(["intercept", *labels], terms.tolist(), strict=True)),
        "clipped": [name for name, v in zip(labels, z[1:], strict=True) if abs(v) >= CLIP],
    }


def policies(gates: Row, v: View, *, cold: bool) -> dict[str, list[float]]:
    arms = {k: np.eye(3)[i].tolist() for i, k in enumerate(EXPERTS)}
    arms["uniform"] = [1 / 3] * 3
    for name in ("fixed", "adaptive"):
        arms[name] = explain(gates[name], v.features, adaptive=name == "adaptive")["weights"]
    arms["winner"] = np.eye(3)[np.argmax(arms["adaptive"])].tolist()
    if cold:
        return {name: [1.0, 0.0, 0.0] for name in arms}
    return arms
