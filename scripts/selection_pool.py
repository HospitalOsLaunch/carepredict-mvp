"""Frozen paired forecasts from the physical, linear and graph experts.

Both learned experts reuse the same zero-scale simulator. A decision mixes
their *distributions* over full paths. A saved pool is an immutable historical
snapshot. Recompute from the stream when evidence changes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import numpy as np

from hospitalos.latent_world.regime import SCALES, frontier, stamp
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import Array, initial_state
from scripts.intrashift_mixture import Mixture, mass, quantiles
from scripts.intrashift_stream import Stream
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import plans

EXPERTS = ("physical", "linear", "graph")
FEATURES = (
    "linear_active_mass",
    "graph_active_mass",
    "linear_expected_scale_fraction",
    "graph_expected_scale_fraction",
    "evidence_freshness",
    "pending_pressure",
    "admission_exposure",
    "queue_pressure",
    "occupied_fraction",
    "work_pressure",
    "effect_disagreement",
)
VERSION = "selection-pool-v1"
SIZE = 1 + 2 * (len(SCALES) - 1)
Row = dict[str, Any]


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, default=stamp, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def identity(req: ScenarioRequest, bundle: str) -> Row:
    return {
        "version": VERSION,
        "bundle": bundle,
        "site": req.origin.hospital_id,
        "at": stamp(req.origin.at),
        "request_sha256": hashlib.sha256(req.model_dump_json().encode()).hexdigest(),
    }


def snapshot(req: ScenarioRequest, stream: Stream) -> Row:
    """Read both estimates and their evidence lineage at one decision cutoff."""
    site, at = req.origin.hospital_id, req.origin.at
    before = stream.db.execute("PRAGMA data_version").fetchone()
    states = {m: asdict(stream.as_of(site, at, m)) for m in EXPERTS[1:]}
    evidence = [asdict(e) for e in stream.intervals(site, at)]
    if before != stream.db.execute("PRAGMA data_version").fetchone():
        raise ValueError("Concurrent observation update. Refresh this decision")
    info = {
        **identity(req, stream.models.key),
        **states,
        "cold_start": not states["graph"]["trials"],
        "evidence_sha256": hashlib.sha256(canonical(evidence)).hexdigest(),
    }
    # Keep identical JSON types for freshly generated and reloaded snapshots.
    result: Row = json.loads(canonical(info))
    return result


def component_weights(info: Row) -> Array:
    """Map expert probabilities to the 13 distinct, trajectory-level components."""
    matrix = np.zeros((len(EXPERTS), SIZE))
    matrix[:, 0] = 1
    if info["cold_start"]:
        return matrix
    for i, model in enumerate(EXPERTS[1:], 1):
        posterior = mass(info[model]["posterior"])
        start = 1 + (i - 1) * (len(SCALES) - 1)
        matrix[i, 0] = posterior[0]
        matrix[i, start : start + len(SCALES) - 1] = posterior[1:]
    return matrix


def features(req: ScenarioRequest, info: Row, effects: Array) -> Array:
    """Bounded observable features only. Pressure scales are fixed, never fit here."""
    queue, occupied, work = initial_state(req).T
    beds = sum(w.beds for w in req.origin.wards)
    g = info["graph"]
    last = g["latest_end"]
    age = (req.origin.at - datetime.fromisoformat(last)).total_seconds() / 3600 if last else None
    if age is not None and age < 0:
        raise ValueError("Evidence follows decision")
    matrix = component_weights(info)
    scales = np.array((0.0, *SCALES[1:], *SCALES[1:]))
    # Spread is computed on the effects of actions only. It varies by horizon.
    spread = float(np.mean(np.ptp(effects[:, 1:], axis=0))) if effects.shape[1] > 1 else 0.0
    values = np.asarray(
        [
            *(1 - matrix[1:, 0]),
            *(matrix[1:] @ scales / max(SCALES)),
            0.0 if age is None else 1 / (1 + age / 8),
            g["pending"] / (4 + g["pending"]),
            g["trials"] / (100 + g["trials"]),
            queue.sum() / (beds + queue.sum()),
            occupied.sum() / beds,
            work.sum() / (30 * beds + work.sum()),
            spread / (60 + spread),
        ],
        dtype=float,
    )
    if values.shape != (len(FEATURES),) or not np.isfinite(values).all():
        raise ValueError("Invalid observable features")
    return np.asarray(values.clip(0, 1))


def expert_mass(weights: Sequence[float]) -> Array:
    raw = np.asarray(weights)
    if (
        raw.shape != (len(EXPERTS),)
        or raw.dtype.kind not in "iuf"
        or any(isinstance(v, (bool, np.bool_)) for v in weights)
        or not np.isfinite(raw).all()
        or (raw < 0).any()
        or not np.isclose(raw.sum(), 1, rtol=0, atol=1e-10)
    ):
        raise ValueError("Require three finite nonnegative expert weights summing to one")
    p = raw.astype(float)
    return np.asarray(p / p.sum())


class View:
    def __init__(self, req: ScenarioRequest, info: Row, horizon: str, waits: Array, means: Array):
        self.samples = req.samples
        self.names = [p.name for p in plans(req)]
        self.units = [w.id for w in req.origin.wards]
        self._horizon = horizon
        self._info = deepcopy(info)
        self._matrix = component_weights(info)
        self._waits = waits
        self._means = means
        self._limits = np.asarray(
            [req.thresholds[u].max_added_wait_patient_minutes for u in self.units]
        )
        self._tolerance = np.asarray(
            [req.thresholds[u].max_wait_exceedance_probability for u in self.units]
        )
        delta = waits - waits[:, :, :1]
        self.effects: Array = np.tensordot(self._matrix, delta.mean(1), axes=1)
        self.features = features(req, info, self.effects)

    def predict(self, weights: Sequence[float], details: bool = False) -> Row:
        experts = expert_mass(weights)
        probabilities = experts @ self._matrix
        # Collapse the exact cold-start point mass before any arithmetic.
        # The floating sum of three normalized expert weights can miss one by an ulp.
        if self._info["cold_start"]:
            probabilities[0] = 1.0
        positive = probabilities > 0
        p = probabilities[positive]
        waits = self._waits[positive]
        total = waits.sum(-1)
        delta = waits - waits[:, :, :1]
        gain = total[:, :, :1] - total
        loss = delta.max(-1) > 60

        def average(x: Array) -> Array:
            return np.asarray(np.tensordot(p, x.mean(axis=1), axes=1))

        def probability(x: Any) -> Array:
            return np.asarray(average(np.asarray(x, dtype=float)).clip(0, 1))

        costs = average(waits)
        mean_change = average(delta)
        over = probability(delta > self._limits)
        flags = (mean_change > self._limits) | (over > self._tolerance)
        expected = costs.sum(-1)
        q = quantiles(total, p)
        g = quantiles(gain, p)
        out: Row = {
            "plans": self.names.copy(),
            "unit_ids": self.units.copy(),
            "predicted_by_unit": costs.tolist(),
            "flagged": flags.any(axis=1).tolist(),
            "choice": self.names[int(expected.argmin())],
            "pareto": frontier(self.names, costs),
            "total_p10": q[0].tolist(),
            "total_p90": q[2].tolist(),
            "gain_p10": g[0].tolist(),
            "gain_p90": g[2].tolist(),
            "p_worse": probability(delta > 0).tolist(),
            "p_loss60": probability(loss).tolist(),
            "p_gain": probability(gain > 0).tolist(),
            "p_success": probability((gain > 0) & ~loss).tolist(),
        }
        if details:
            conditional = total.mean(1)
            within = p @ total.var(1)
            between = p @ ((conditional - expected) ** 2)
            out.update(
                scope="synthetic_development",
                recommendation_status="comparison_only",
                selected_plan="no_op",
                fallback="no_op",
                horizon=self._horizon,
                snapshot=deepcopy(self._info),
                experts=list(EXPERTS),
                weights=experts.tolist(),
                component_order=["physical"]
                + [f"{m}-{s}" for m in EXPERTS[1:] for s in SCALES[1:]],
                component_weights=probabilities.tolist(),
                features=dict(zip(FEATURES, self.features.tolist(), strict=True)),
                expert_effects=self.effects.tolist(),
                draws_per_component=waits.shape[1],
                mean=np.tensordot(p, self._means[positive], axes=1).tolist(),
                mean_change_by_unit=mean_change.tolist(),
                flagged_by_unit=flags.tolist(),
                probability_above_limit=over.tolist(),
                expected_total=expected.tolist(),
                total_p50=q[1].tolist(),
                gain_p50=g[1].tolist(),
                total_variance_within_component=within.tolist(),
                total_variance_between_components=between.tolist(),
                total_sd=np.sqrt(within + between).tolist(),
            )
        return out


def digest(info: Row, arrays: dict[str, Array]) -> str:
    h = hashlib.sha256(canonical(info))
    for k, a in sorted(arrays.items()):
        h.update(canonical([k, a.shape, a.dtype.str]))
        h.update(a.tobytes())
    return h.hexdigest()


class Pool:
    """Collect both horizons once with the paired simulator used by MAIN-H4-12."""

    def __init__(self, req: ScenarioRequest, models: Models, stream: Stream):
        if stream.models.key != models.key:
            raise ValueError("Stream and forecast bundle differ")
        info = snapshot(req, stream)
        mix = Mixture(req, models)
        # Reuse the exact simulated atoms, before MAIN-H4-12 marginalizes them.
        parts = [mix._component("graph", 0.0)]
        for s in SCALES[1:]:
            parts.append(mix._component("linear", s))
        for s in SCALES[1:]:
            parts.append(mix._component("graph", s))
        arrays = {h: np.stack([c.waits[h] for c in parts]) for h in ("H4", "H8")}
        arrays["means"] = np.stack([c.means for c in parts])
        self._init(req, info, arrays)

    def _init(self, req: ScenarioRequest, info: Row, arrays: dict[str, Array]) -> None:
        menu = plans(req)
        n, u = len(menu), len(req.origin.wards)
        shapes = {
            "H4": (SIZE, req.samples, n, u),
            "H8": (SIZE, req.samples, n, u),
            "means": (SIZE, n, 16, u, 8),
        }
        if req.horizon_hours != 8 or any(
            arrays[k].shape != shape
            or arrays[k].dtype != np.float64
            or not np.isfinite(arrays[k]).all()
            or np.any(arrays[k] < 0)
            for k, shape in shapes.items()
        ):
            raise ValueError("Invalid pool dimensions or values")
        for a in arrays.values():
            a.setflags(write=False)
        self._req = req.model_copy(deep=True)
        self._info = deepcopy(info)
        self._arrays = arrays

    @property
    def info(self) -> Row:
        return deepcopy(self._info)

    def view(self, horizon: str) -> View:
        if horizon not in ("H4", "H8"):
            raise ValueError("Require H4 or H8")
        steps = 8 if horizon == "H4" else 16
        return View(
            self._req,
            self._info,
            horizon,
            self._arrays[horizon],
            self._arrays["means"][:, :, :steps],
        )

    def save(self, path: Path) -> None:
        checksum = digest(self._info, self._arrays)
        with NamedTemporaryFile(dir=path.parent, delete=False) as f:
            try:
                np.savez_compressed(
                    f,
                    info=canonical(self._info).decode(),
                    sha256=checksum,
                    H4=self._arrays["H4"],
                    H8=self._arrays["H8"],
                    means=self._arrays["means"],
                )
                f.close()
                Path(f.name).replace(path)
            finally:
                Path(f.name).unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path, req: ScenarioRequest, bundle: str) -> Pool:
        """Check snapshot identity. Match snapshot(req, stream) separately to reuse live."""
        with np.load(path, allow_pickle=False) as data:
            if set(data.files) != {"H4", "H8", "means", "info", "sha256"}:
                raise ValueError("Unexpected pool fields")
            info = json.loads(data["info"].item())
            arrays = {k: data[k] for k in ("H4", "H8", "means")}
            if digest(info, arrays) != data["sha256"].item() or any(
                info.get(k) != v for k, v in identity(req, bundle).items()
            ):
                raise ValueError("Stale or corrupted pool")
        result = cls.__new__(cls)
        result._init(req, info, arrays)
        return result
