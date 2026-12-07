"""H4-20 development data: observed histories after successive staffing decisions.

This isolated ward environment uses the conservation equations of
``latent_ward_stream``. The historical generator and the product are unchanged.
It models staffing transfers only. Transport, cleaning and SMR commitments are
outside this corpus. Mechanism labels and random tapes belong to the evaluator;
the model receives only ``Origin`` and the proposed ``Move`` objects.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.stats import poisson  # type: ignore[import-untyped]

from hospitalos.latent_world.contract import Commitment, Edge, Frame, Move, Origin, Reading, Ward
from hospitalos.latent_world.model import HISTORY

Array = NDArray[np.float64]
Mode = Literal["natural", "paired", "interventional"]
MECHANISMS = ("standard", "neutral", "reversed")
PRESSURES = ("normal", "surge", "recovery")
VERSION = "MAIN-H4-20/sequential-staffing-v1"
START = datetime(2026, 6, 1, 8, tzinfo=UTC)
ENDPOINTS = tuple(float(t) for t in range(30, 241, 30))


def _integer(value: int, name: str, minimum: int = 0) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Invalid {name}")


def observed(origin: Origin) -> Array:
    """The three publicly observed target channels in physical units."""
    rows = origin.history[-1].wards
    return np.array(
        [
            [rows[w.id].waiting, rows[w.id].occupied, rows[w.id].nursing_backlog_minutes]
            for w in origin.wards
        ],
        dtype=float,
    )


class SequentialWorld:
    """One fixed exogenous tape, with exact forks and half-hour observations.

    ``clone()`` preserves the tape. ``clone(stream=k)`` changes future innovations
    only, after copying the realized state and its history. Neither operation
    exposes the mechanism to a forecasting model. Each step registers its new
    action once; subsequent empty steps continue the remaining commitments.
    """

    def __init__(
        self,
        site: int,
        episode: int = 0,
        *,
        seed: int = 19421,
        nodes: int = 4,
        mechanism: str = "standard",
        pressure: str = "normal",
        stream: int = 0,
    ):
        for value, name in (
            (site, "site"),
            (episode, "episode"),
            (seed, "seed"),
            (stream, "stream"),
        ):
            _integer(value, name)
        _integer(nodes, "ward count", 2)
        if nodes > 32 or mechanism not in MECHANISMS or pressure not in PRESSURES:
            raise ValueError("Invalid ward count or evaluator mechanism")
        self.site, self.episode, self.seed, self.stream = site, episode, seed, stream
        self.mechanism, self.pressure = mechanism, pressure
        self.parent_id = f"seq-{seed}-{site}-{episode}"
        self.tick, self.prior_actions, self._quarter = 0, 0, -2 * HISTORY
        self._start = START + timedelta(days=episode)
        layout = np.random.default_rng([7951, site])
        self._beds = layout.integers(9, 18, nodes).astype(float)
        self._nurses = layout.uniform(2.3, 4.5, nodes)
        self._rates = layout.uniform(1.8, 4.2, nodes)
        self._graph = np.zeros((nodes, nodes))
        order = layout.permutation(nodes)
        for a, b in zip(order, np.roll(order, 1), strict=True):
            self._graph[a, b] = layout.uniform(0.4, 0.95)
            self._graph[b, a] = layout.uniform(0.4, 0.95)
        r = np.random.default_rng([seed, site, episode, 41])
        self._occupied = np.floor(self._beds * r.uniform(0.48, 0.99, nodes))
        self._waiting = r.integers(0, 9, nodes).astype(float)
        self._work = r.uniform(5, 100, nodes)
        self._phase = float(r.uniform(0, np.pi * 2))
        self._local = r.normal(0, 0.3, nodes)
        self._commitments: list[Commitment] = []
        self._history: list[Frame] = []
        self._arrivals_two = np.zeros(nodes)
        self._arrived = np.zeros(nodes)
        self._departed = np.zeros(nodes)
        self._initial_patients = self._occupied + self._waiting
        for _ in range(2 * HISTORY):
            self._advance_quarter()

    @property
    def origin(self) -> Origin:
        """The sole observation passed to policies; no hidden law or tape fields."""
        wards = tuple(
            Ward(id=f"U{i}", beds=int(b), nurses=float(n), arrivals_per_hour=float(r))
            for i, (b, n, r) in enumerate(zip(self._beds, self._nurses, self._rates, strict=True))
        )
        edges = tuple(
            Edge(source=f"U{j}", target=f"U{i}", weight=float(self._graph[i, j]))
            for i, j in np.argwhere(self._graph > 0)
        )
        at = self._start + timedelta(minutes=15 * self._quarter)
        return Origin(
            hospital_id=f"S{self.site}",
            at=at,
            configuration_available_at=self._start,
            wards=wards,
            edges=edges,
            history=tuple(self._history[-HISTORY:]),
            commitments=tuple(self._commitments),
        ).model_copy(deep=True)

    @property
    def conservation_error(self) -> Array:
        return np.asarray(
            self._waiting
            + self._occupied
            - (self._initial_patients + self._arrived - self._departed),
            dtype=np.float64,
        )

    def clone(self, *, stream: int | None = None) -> SequentialWorld:
        result = copy.deepcopy(self)
        if stream is not None:
            _integer(stream, "stream")
            result.stream = stream
        return result

    def admissible_actions(self) -> tuple[tuple[Move, ...], ...]:
        """A fixed menu from public commitments and roster, without future outcomes."""
        origin = self.origin
        options: list[tuple[Move, ...]] = [()]
        inherited = origin.decision_commitments()
        for edge in origin.edges:
            for fte, duration in ((0.25, 60.0), (0.5, 120.0)):
                move = Move(
                    source=edge.source, target=edge.target, start_min=0.0, end_min=duration, fte=fte
                )
                try:
                    origin.check_moves(inherited + (move,))
                except ValueError:
                    continue
                options.append((move,))
        return tuple(options)

    def step(self, action: tuple[Move, ...] = ()) -> Origin:
        """Apply one new decision, then observe thirty elapsed physical minutes."""
        origin = self.origin
        if not isinstance(action, tuple) or any(not isinstance(m, Move) for m in action):
            raise ValueError("Actions must be a tuple of staffing moves")
        if any(m.start_min % 15 or m.end_min % 15 for m in action):
            raise ValueError("This ward environment requires quarter-hour action boundaries")
        origin.check_moves(origin.decision_commitments(480.0) + action)
        if len(self._commitments) + len(action) > 32:
            raise ValueError("Too many concurrent commitments")
        if action:
            self.prior_actions += 1
            for i, move in enumerate(action):
                self._commitments.append(
                    Commitment(
                        **move.model_dump(),
                        commitment_id=f"{self.parent_id}-{self.tick}-{i}",
                        available_at=origin.at,
                        reference_at=origin.at,
                    )
                )
        for _ in range(2):
            self._advance_quarter()
        self.tick += 1
        return self.origin

    def rollout(
        self,
        action: tuple[Move, ...] = (),
        *,
        steps: int = 8,
        stream: int | None = None,
    ) -> Array:
        _integer(steps, "rollout steps", 1)
        if steps > 16:
            raise ValueError("The development forecast supports at most eight hours")
        fork = self.clone(stream=stream)
        return np.stack([observed(fork.step(action if i == 0 else ())) for i in range(steps)])

    def _staffing(self) -> Array:
        at = self._start + timedelta(minutes=15 * self._quarter)
        delta = np.zeros_like(self._nurses)
        for c in self._commitments:
            anchor = c.reference_at or c.available_at
            if (
                anchor + timedelta(minutes=c.start_min)
                <= at
                < anchor + timedelta(minutes=c.end_min)
            ):
                delta[int(c.source[1:])] -= c.fte
                delta[int(c.target[1:])] += c.fte
        return delta

    def _advance_quarter(self) -> None:
        # Fixed-size event draws keyed by physical time preserve counterfactual
        # pairing even when different actions alter Poisson rates or queue sizes.
        r = np.random.default_rng(
            [self.seed, self.site, self.episode, self.stream, self._quarter + 2 * HISTORY, 9323]
        )
        self._local = 0.81 * self._local + r.normal(0, 0.29, len(self._beds))
        arrival_u, exit_u, admit_u = r.uniform(1e-12, 1.0, (3, len(self._beds)))
        work_noise = r.normal(0, 2, len(self._beds))
        pressure = self._graph @ (self._waiting / self._beds)
        surge = 0.33 if self.pressure == "surge" else 0.0
        if self.pressure == "recovery":
            surge = 0.45 * max(0.0, 1 - max(0, self._quarter) / 32)
        mean = (
            self._rates
            * 0.25
            * np.exp(
                0.27 * np.sin(self._phase + (self._quarter + 2 * HISTORY) * 0.19)
                + 0.25 * self._local
                + 0.26 * np.minimum(pressure, 2)
                + surge
            )
        )
        arrivals = np.asarray(poisson.ppf(arrival_u, mean), dtype=float)
        delta = self._staffing()
        effect = {"standard": 1.0, "neutral": 0.0, "reversed": -0.5}[self.mechanism]
        staff = np.maximum(0.05, self._nurses + effect * delta)
        departed = np.minimum(
            self._occupied,
            np.floor(
                np.maximum(
                    0, (0.45 + 0.085 * self._occupied) * staff / self._nurses - 0.006 * self._work
                )
                + exit_u
            ),
        )
        after = self._occupied - departed
        slots = np.maximum(
            0, 0.18 + 0.58 * staff + 0.15 * np.maximum(0, 3 - self._local) - 0.009 * self._work
        )
        admitted = np.minimum(
            np.minimum(self._waiting + arrivals, self._beds - after), np.floor(slots + admit_u)
        )
        self._occupied = after + admitted
        self._waiting += arrivals - admitted
        self._work = np.maximum(
            0,
            0.76 * self._work
            + 1.8 * self._occupied
            + 4.4 * admitted
            + 2.6 * self._waiting
            + 9 * pressure
            - 7.9 * staff
            + work_noise,
        )
        self._arrived += arrivals
        self._departed += departed
        self._arrivals_two += arrivals
        self._quarter += 1
        at = self._start + timedelta(minutes=15 * self._quarter)
        if self._quarter % 2 == 0:
            readings = {
                f"U{i}": Reading(
                    waiting=float(self._waiting[i]),
                    occupied=float(self._occupied[i]),
                    nursing_backlog_minutes=float(self._work[i]),
                    arrivals=float(self._arrivals_two[i]),
                    staffing_delta=float(delta[i]),
                )
                for i in range(len(self._beds))
            }
            self._history.append(Frame(at=at, available_at=at, wards=readings))
            self._history = self._history[-HISTORY:]
            self._arrivals_two = np.zeros_like(self._beds)
        self._commitments = [
            c
            for c in self._commitments
            if (c.reference_at or c.available_at) + timedelta(minutes=c.end_min) > at
        ]
        if np.any(self.conservation_error != 0) or np.any(self._nurses + delta < -1e-9):
            raise ValueError("Physical conservation or staffing violated")


@dataclass(frozen=True)
class SequentialTransition:
    site: int
    split: str
    episode_id: str
    parent_id: str
    tick: int
    prior_actions: int
    mode: Mode
    mechanism_family: str
    pressure: str
    seed: int
    origin: Origin
    action: tuple[Move, ...]
    executed_action: tuple[Move, ...]
    factual: Array
    control: Array
    next_origin: Origin

    def __post_init__(self) -> None:
        expected = (8, len(self.origin.wards), 3)
        for values in (self.factual, self.control):
            if values.shape != expected or not np.isfinite(values).all():
                raise ValueError("Incomplete paired H4 trajectory")
            values.flags.writeable = False
        if self.next_origin.at != self.origin.at + timedelta(minutes=30):
            raise ValueError("Transition must advance one half hour")
        branch = self.factual if self.executed_action == self.action else self.control
        if self.executed_action not in ((), self.action) or not np.array_equal(
            observed(self.next_origin), branch[0]
        ):
            raise ValueError("Next observation does not match the executed branch")
        if self.next_origin.history[:-1] != self.origin.history[1:]:
            raise ValueError("An intervention changed the observed prefix")


def generate_corpus(
    sites: Iterable[int],
    *,
    episodes_per_site: int = 1,
    split: str = "development",
    mode: Mode = "interventional",
    seed: int = 19421,
    nodes: int = 4,
    decisions: int = 16,
    mechanism: str = "standard",
    pressure: str = "normal",
) -> tuple[SequentialTransition, ...]:
    """Equal numbers of origins under natural, paired-only or closed-loop exposure.

    ``paired`` advances naturally but labels a proposed isolated action at each
    origin. ``interventional`` actually executes exploratory feasible actions,
    creating origins after prior interventions. No outcome selects the action.
    Branches forecast four hours from each origin, including origins late in H8;
    a guard-level evaluator must stop its realized score at the guard boundary.
    """
    _integer(episodes_per_site, "episode count", 1)
    _integer(decisions, "decision count", 1)
    ids = tuple(sites)
    if not ids or len(ids) != len(set(ids)) or decisions > 16 or not split.strip():
        raise ValueError("Require unique sites, a partition and at most sixteen decisions")
    if mode not in ("natural", "paired", "interventional"):
        raise ValueError("Unknown corpus mode")
    result = []
    for site in ids:
        for episode in range(episodes_per_site):
            world = SequentialWorld(
                site, episode, seed=seed, nodes=nodes, mechanism=mechanism, pressure=pressure
            )
            for tick in range(decisions):
                origin, prior = world.origin, world.prior_actions
                rng = np.random.default_rng([seed, site, episode, tick, 1619])
                options = world.admissible_actions()
                action: tuple[Move, ...] = ()
                if mode != "natural" and len(options) > 1 and (tick == 0 or rng.random() < 0.65):
                    action = options[int(rng.integers(1, len(options)))]
                factual = world.rollout(action)
                control = world.rollout(()) if action else factual.copy()
                executed = action if mode == "interventional" else ()
                next_origin = world.step(executed)
                result.append(
                    SequentialTransition(
                        site,
                        split,
                        f"{world.parent_id}-{mechanism}-{pressure}-{mode}",
                        world.parent_id,
                        tick,
                        prior,
                        mode,
                        mechanism,
                        pressure,
                        seed,
                        origin,
                        action,
                        executed,
                        factual,
                        control,
                        next_origin,
                    )
                )
    return tuple(result)


def validate_partitions(
    *corpora: Iterable[SequentialTransition],
    separate_mechanisms: bool = False,
) -> None:
    """Reject site/parent leakage; optionally require held-out mechanism families."""
    owners: dict[tuple[str, object], str] = {}
    for corpus in corpora:
        for row in corpus:
            keys: list[tuple[str, object]] = [("site", row.site), ("parent", row.parent_id)]
            if separate_mechanisms:
                keys.append(("mechanism", row.mechanism_family))
            for key in keys:
                if key in owners and owners[key] != row.split:
                    raise ValueError(f"Partition leakage for {key[0]}")
                owners[key] = row.split
