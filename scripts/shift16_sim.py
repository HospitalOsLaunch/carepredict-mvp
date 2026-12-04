"""Restart the frozen H8 physical and linear paths from a completed ward history.

Time stays on the original request clock. Each review has a distinct common
random tape. Only the reported prefix drives reconstruction of the current
stocks and of the delayed peer messages. No nearest-neighbour matching.
"""

from __future__ import annotations

import numpy as np
import torch
from scipy.special import expit  # type: ignore[import-untyped]
from scipy.stats import binom  # type: ignore[import-untyped]

from hospitalos.latent_world import admission_residual as residual
from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.departures import stay_parameters
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from hospitalos.latent_world.scenarios import (
    Array,
    ScenarioTape,
    available_staff,
    common_tape,
    initial_state,
    transfer_features,
    work_features,
)
from scripts.latent_bed_turnover_benchmark import check_stocks
from scripts.latent_regime import Models
from scripts.latent_resource_training_data import Plan
from scripts.regime_replay import Replay
from scripts.shift16_stock import Stocks

SIGNS = np.asarray([1.0, 0.0, -1.0])[:, None, None, None]


def _admit(u: Array, n: Array, p: Array) -> Array:
    """Paired inverse binomial CDF for small ward capacities.

    Accumulate from zero. Fall back to SciPy in the tails, near a CDF
    boundary or if the lower-tail recurrence is numerically awkward.
    """
    u = np.broadcast_to(u, p.shape)
    mass = (1 - p) ** n
    cdf = mass.copy()
    out = np.zeros_like(n)
    uncertain = np.abs(u - cdf) < 1e-10
    odds = p / np.maximum(1 - p, 1e-300)
    for k in range(1, 13):
        more = (u > cdf) & (n >= k)
        if not more.any():
            break
        out += more
        mass *= np.where(more, (n + 1 - k) / k * odds, 0)
        cdf += mass
        uncertain |= more & (np.abs(u - cdf) < 1e-10)
    fallback = uncertain | ((u > cdf) & (n > out)) | (p > 0.999)
    if fallback.any():
        out[fallback] = binom.ppf(u[fallback], n[fallback], p[fallback])
    return out


class _Review:
    """Request-local paired randomness for one review time."""

    def __init__(
        self, tape: ScenarioTape, stock: Stocks, t: int, beds: Array, stay: tuple[float, float]
    ):
        self.tape = tape
        self.stock = stock
        # Cohort discharge hazards depend only on age. Tabulate exits once for
        # every possible surviving count, using the same quantile as simulate.
        scale, shape = stay
        self.left: dict[int, Array] = {}
        counts = np.arange(int(beds.max()) + 1, dtype=float)
        for h in range(max(1, t), 16):
            ages = 0.5 * np.arange(h - 1, -1, -1)
            hazard = -np.expm1(-(((ages + 0.5) / scale) ** shape - (ages / scale) ** shape))
            u = np.clip(tape.exit[h, :h], 1e-12, 1 - 1e-12)
            # Almost all short-interval cohort quantiles are zero.
            active = u[..., None] > ((1 - hazard[:, None, None, None]) ** counts - 1e-12)
            a, b, c, d = np.nonzero(active)
            table = np.zeros(active.shape, dtype=float)
            table[a, b, c, d] = binom.ppf(u[a, b, c], d, hazard[a])
            self.left[h] = table

    def departures(self, h: int, cohorts: Array) -> Array:
        age = np.arange(h)[:, None, None, None, None]
        draw = np.arange(16)[None, None, :, None, None]
        unit = np.arange(3)
        left = self.left[h][age, draw, unit, cohorts[:h].astype(np.intp)]
        cohorts[:h] -= left
        return np.asarray(left.sum(0))


class Simulator:
    """One synthetic site and one decision origin. Inputs are not evaluator tapes."""

    def __init__(self, req: ScenarioRequest, models: Models):
        if req.samples != 16 or len(req.origin.wards) != 3:
            raise ValueError("Require sixteen draws and three wards")
        self.physical = models.physical()
        runner = Replay(req, self.physical)
        self.req = runner.req
        policy = models.policy(self.req, "linear", 1.0, "shift16")
        corr = policy.correction
        if corr is None or corr.net is None or corr.net.kind != "linear":
            raise ValueError("Require a frozen linear correction")
        corr.validate(self.req, policy.base, policy.weights)
        self.net = corr.net
        x, self.graph = residual.context(self.req, policy.base)
        self.zero = self.net.start(x)
        self.beds = np.array([w.beds for w in self.req.origin.wards], dtype=float)
        self.initial = initial_state(self.req)
        flow = policy.weights["turnover_readouts"]["no_latent"]
        self.transfer = np.asarray(flow["admit"])
        self.work = np.asarray(flow["work"])
        self.noise = float(flow["noise"])
        self.stay = stay_parameters(None, np.asarray(policy.weights["stay"]))
        self.reviews = {0: _Review(runner.tape, Stocks(runner), 0, self.beds, self.stay)}
        self.staff: dict[tuple[Move, ...], Array] = {}

    def _review(self, t: int) -> _Review:
        if t not in self.reviews:
            seed = int(np.random.SeedSequence([self.req.seed, 1601, t]).generate_state(1)[0]) % (
                2**31
            )
            req = self.req.model_copy(update={"seed": seed})
            # A conditional restart reconstructs live dispatch jobs.
            # Skip the unused unconditional allocations for every priority.
            tape = common_tape(req, self.physical.weights)
            stock = Stocks.from_tape(req, self.physical, tape)
            self.reviews[t] = _Review(tape, stock, t, self.beds, self.stay)
        return self.reviews[t]

    def _schedule(self, plans: list[Plan], t: int) -> Array:
        if not plans:
            raise ValueError("Require a continuation")
        for p in plans:
            if t and (p.priority != plans[0].priority or p.cleaning != plans[0].cleaning):
                raise ValueError("Cannot replace an issued priority")
            if t and tuple(m for m in p.moves if m.start_min < 30 * t) != tuple(
                m for m in plans[0].moves if m.start_min < 30 * t
            ):
                raise ValueError("Cannot change earlier nursing commitments")
            if p.moves not in self.staff:
                self.req.check_plan(p.moves)
                self.staff[p.moves] = available_staff(self.req, p.moves)
        return np.stack([self.staff[p.moves] for p in plans], axis=1)

    def _memory(self, prefix: Array, staff: Array) -> torch.Tensor:
        """Replay lagged inputs using observed flows and the preceding stocks."""
        state = self.zero
        q, occ, work = self.initial.T
        for h, row in enumerate(prefix):
            arrivals, exits, blocked = row[:, 3], row[:, 5], row[:, 6]
            x = residual.inputs(
                self.beds, staff[h], q + arrivals, occ - exits, work, arrivals, exits, blocked
            )
            state, _ = self.net.step(
                torch.as_tensor(x[None], dtype=torch.float32), self.graph, state
            )
            q, occ, work = row[:, :3].T
        return state

    @torch.inference_mode()
    def paths(self, plans: list[Plan], prefix: Array) -> Array:
        """[sign, draw, plan, tick, ward, channel]. Prefix contains completed ticks only."""
        prefix = np.asarray(prefix, dtype=float)
        if prefix.ndim != 3 or prefix.shape[1:] != (3, 8) or len(prefix) >= 16:
            raise ValueError("Expected zero to fifteen complete half-hours")
        t = len(prefix)
        if t:
            check_stocks(self.beds, self.initial, prefix)
            counts = np.delete(prefix, 2, axis=-1)
            prior = np.vstack((self.initial[:, 1], prefix[:-1, :, 1]))
            if (counts != np.floor(counts)).any() or (prefix[:, :, 5] > prior).any():
                raise ValueError("Impossible patient or bed history")
        staff = self._schedule(plans, t)
        review = self._review(t)
        tape = review.tape
        old, survivors, clean = review.stock.restart(plans, prefix, tape)
        shape = (3, 16, len(plans), 3)
        paths = np.empty((*shape[:3], 16, 3, 8))
        paths[:, :, :, :t] = prefix
        cohorts = np.empty((16, *shape))
        cohorts[:t] = survivors[:, None, None, None, :]
        state = self._memory(prefix, staff[:, 0]).expand(3 * 16 * len(plans), -1, -1)
        q, occ, work = (prefix[-1, :, :3] if t else self.initial).T
        for h in range(t, 16):
            arrivals = tape.inflow[h][None, :, None, :]
            exits = np.broadcast_to(old[h], shape)
            if h:
                exits = exits + review.departures(h, cohorts)
            blocked = clean(h, exits)
            q = q + arrivals
            occ = occ - exits
            feasible = np.minimum(q, self.beds - occ - blocked)
            if (feasible < 0).any() or (occ < 0).any():
                raise ValueError("Impossible simulated census")
            x = residual.inputs(self.beds, staff[h], q, occ, work, arrivals, exits, blocked)
            state, delta = self.net.step(
                torch.as_tensor(x.reshape(-1, 3, 8), dtype=torch.float32), self.graph, state
            )
            xf = transfer_features(staff[h], work, self.beds, np.zeros_like(work))
            logits = xf[..., :-1] @ self.transfer + SIGNS * delta.numpy().reshape(shape)
            admitted = _admit(
                np.clip(tape.admit[h][None, :, None, :], 1e-12, 1 - 1e-12), feasible, expit(logits)
            )
            cohorts[h] = admitted
            occ = occ + admitted
            q = q - admitted
            xw = work_features(work, occ, q, admitted, staff[h], self.beds, np.zeros_like(work))
            work = np.maximum(
                0,
                self.beds * (xw[..., :-1] @ self.work)
                + tape.noise[h][None, :, None, :] * self.noise,
            )
            paths[:, :, :, h] = np.stack(
                np.broadcast_arrays(
                    q, occ, work, arrivals, admitted, exits, blocked, self.beds - occ - blocked
                ),
                axis=-1,
            )
        return paths
