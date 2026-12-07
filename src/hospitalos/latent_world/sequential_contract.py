"""Pure chronology and commitment checks for explicit research decision journals.

A read of a bulletin does not create one of these records. The experiment runner
records a step only after the environment has applied the accepted action and
returned the next observation. This contract does not authorize an intervention.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from hospitalos.latent_world.contract import Move, Origin
from hospitalos.latent_world.sequential_risk import content_hash


@dataclass(frozen=True)
class OperationalCommitment:
    """An optional dated reservation carried beside the graph's nursing loans."""

    commitment_id: str
    resource_id: str
    kind: Literal["transport", "smr", "cleaning", "bed"]
    available_at: datetime
    start_at: datetime
    end_at: datetime

    def __post_init__(self) -> None:
        if (
            not self.commitment_id
            or not self.resource_id
            or self.kind not in {"transport", "smr", "cleaning", "bed"}
        ):
            raise ValueError("Invalid operational commitment identity")
        if any(t.tzinfo is None for t in (self.available_at, self.start_at, self.end_at)):
            raise ValueError("Commitment times must be timezone aware")
        if not self.available_at <= self.start_at < self.end_at:
            raise ValueError("A commitment must be known before its positive exposure window")


def _reservations(rows: tuple[OperationalCommitment, ...], at: datetime) -> None:
    if len({r.commitment_id for r in rows}) != len(rows):
        raise ValueError("Duplicate operational commitment")
    if any(r.available_at > at for r in rows):
        raise ValueError("Operational commitment was unavailable at decision time")
    for i, a in enumerate(rows):
        for b in rows[i + 1 :]:
            if a.resource_id == b.resource_id and max(a.start_at, b.start_at) < min(
                a.end_at, b.end_at
            ):
                raise ValueError("Overlapping reservations of one physical resource")


@dataclass(frozen=True)
class DecisionStep:
    site_id: str
    episode_id: str
    bulletin_id: str
    tick: int
    model_hash: str
    before: Origin
    after: Origin
    proposed: tuple[Move, ...]
    accepted: tuple[Move, ...]
    executed: tuple[Move, ...]
    reason: str
    reservations_before: tuple[OperationalCommitment, ...] = ()
    reservations_after: tuple[OperationalCommitment, ...] = ()
    executed_reservations: tuple[OperationalCommitment, ...] = ()
    cancelled_commitments: tuple[str, ...] = ()
    _frozen_fingerprint: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            not self.episode_id
            or not self.bulletin_id
            or not self.reason
            or type(self.tick) is not int
            or self.tick < 0
            or len(self.model_hash) != 64
            or any(c not in "0123456789abcdef" for c in self.model_hash)
        ):
            raise ValueError("Invalid decision identity")
        if self.site_id != self.before.hospital_id or self.site_id != self.after.hospital_id:
            raise ValueError("A decision cannot cross hospital boundaries")
        if self.after.at != self.before.at + timedelta(minutes=30):
            raise ValueError("A realized decision step advances thirty minutes")
        if self.after.history[:-1] != self.before.history[1:]:
            raise ValueError("A decision changed the observed prefix")
        if self.before.observed_at != self.before.at or self.after.observed_at != self.after.at:
            raise ValueError("This research step requires complete observed half-hours")
        if self.accepted not in ((), self.proposed) or self.executed not in ((), self.accepted):
            raise ValueError("Realized exposure must follow the accepted proposal")
        if len(set(self.executed)) != len(self.executed):
            raise ValueError("Duplicate executed nursing action")
        self.before.check_moves(self.before.decision_commitments(480.0) + self.proposed)
        for origin in (self.before, self.after):
            if any(frame.available_at > origin.at for frame in origin.history):
                raise ValueError("Observation was not available at the decision time")
            if any(c.available_at > origin.at for c in origin.commitments):
                raise ValueError("Nursing commitment was unavailable at decision time")
        cancelled = set(self.cancelled_commitments)
        if len(cancelled) != len(self.cancelled_commitments):
            raise ValueError("Duplicate cancellation")
        old = {c.commitment_id: c for c in self.before.commitments}
        new = {c.commitment_id: c for c in self.after.commitments}
        if len(new) != len(self.after.commitments) or len(old) != len(self.before.commitments):
            raise ValueError("Duplicate nursing commitment")
        if any(new[key] != old[key] for key in set(old) & set(new)):
            raise ValueError("An inherited nursing identity cannot be rewritten or resurrected")
        for key, c in old.items():
            if c.reference_at is None:
                raise ValueError("Inherited exposures require a fixed absolute anchor")
            active = (c.reference_at or self.before.observed_at) + timedelta(minutes=c.end_min)
            if key not in cancelled and active > self.after.at and new.get(key) != c:
                raise ValueError("An inherited nursing commitment was lost or changed")
        new_moves = []
        for key, c in new.items():
            if key not in old:
                move = Move(**{k: getattr(c, k) for k in Move.model_fields})
                new_moves.append(move)
                if (
                    move not in self.executed
                    or c.available_at != self.before.at
                    or c.reference_at != self.before.at
                ):
                    raise ValueError("An unexecuted action created a nursing commitment")
        active_executed = [m for m in self.executed if m.end_min > 30]
        if len(new_moves) != len(active_executed) or set(new_moves) != set(active_executed):
            raise ValueError("Executed active exposures and new commitments must correspond")
        _reservations(self.reservations_before, self.before.at)
        _reservations(self.reservations_after, self.after.at)
        _reservations(self.executed_reservations, self.before.at)
        previous = {c.commitment_id: c for c in self.reservations_before}
        following = {c.commitment_id: c for c in self.reservations_after}
        if any(following[key] != previous[key] for key in set(previous) & set(following)):
            raise ValueError("An operational identity cannot be rewritten or resurrected")
        executed_bookings = {c.commitment_id: c for c in self.executed_reservations}
        if set(executed_bookings) & set(previous):
            raise ValueError("Cannot execute an existing reservation again")
        additions = {key: c for key, c in following.items() if key not in previous}
        active_bookings = {
            key: c for key, c in executed_bookings.items() if c.end_at > self.after.at
        }
        if additions != active_bookings:
            raise ValueError("New reservations must correspond to explicitly executed bookings")
        for key, booking in previous.items():
            if (
                key not in cancelled
                and booking.end_at > self.after.at
                and following.get(key) != booking
            ):
                raise ValueError("An inherited operational reservation was lost or changed")
        if cancelled - (set(old) | set(previous)):
            raise ValueError("Cannot cancel an unknown commitment")
        if cancelled & (set(new) | set(following)):
            raise ValueError("Cancelled commitments cannot remain active")
        # Origin and Frame are frozen models, but Frame.wards remains a mutable
        # dictionary. Bind the complete validated snapshot rather than relying
        # on shallow dataclass/Pydantic immutability or object identity.
        object.__setattr__(self, "_frozen_fingerprint", content_hash(self._payload()))

    def _payload(self) -> dict[str, Any]:
        def reserve(c: OperationalCommitment) -> dict[str, str]:
            return {
                "id": c.commitment_id,
                "resource": c.resource_id,
                "kind": c.kind,
                "available_at": c.available_at.isoformat(),
                "start_at": c.start_at.isoformat(),
                "end_at": c.end_at.isoformat(),
            }

        return {
            "site_id": self.site_id,
            "episode_id": self.episode_id,
            "bulletin_id": self.bulletin_id,
            "tick": self.tick,
            "model_hash": self.model_hash,
            "before": self.before.model_dump(mode="json"),
            "after": self.after.model_dump(mode="json"),
            "proposed": [m.model_dump(mode="json") for m in self.proposed],
            "accepted": [m.model_dump(mode="json") for m in self.accepted],
            "executed": [m.model_dump(mode="json") for m in self.executed],
            "reason": self.reason,
            "reservations_before": [reserve(c) for c in self.reservations_before],
            "reservations_after": [reserve(c) for c in self.reservations_after],
            "executed_reservations": [reserve(c) for c in self.executed_reservations],
            "cancelled_commitments": list(self.cancelled_commitments),
        }

    def _checked_payload(self) -> dict[str, Any]:
        payload = self._payload()
        if content_hash(payload) != self._frozen_fingerprint:
            raise ValueError("Decision contents changed after the validated snapshot was frozen")
        return payload

    def check_integrity(self) -> None:
        """Reject mutations of nested observation or commitment containers."""
        self._checked_payload()

    def to_dict(self) -> dict[str, Any]:
        """Serialize a fresh copy only if the originally validated content survives."""
        return self._checked_payload()

    @property
    def fingerprint(self) -> str:
        self.check_integrity()
        return self._frozen_fingerprint


def append_step(journal: tuple[DecisionStep, ...], step: DecisionStep) -> tuple[DecisionStep, ...]:
    """Explicit, idempotent append; a repeated ID with different content fails."""
    # Validate the whole prefix, including older observations no longer present
    # in the latest sliding window. Replay must not conceal a mutated record.
    for existing in journal:
        existing.check_integrity()
    step.check_integrity()
    matches = [row for row in journal if row.bulletin_id == step.bulletin_id]
    if matches:
        if matches[0].fingerprint == step.fingerprint:
            return journal
        raise ValueError("A recorded bulletin cannot be rewritten")
    if journal:
        prev = journal[-1]
        if (prev.site_id, prev.episode_id) != (step.site_id, step.episode_id):
            raise ValueError("A journal belongs to one site and one episode")
        if step.tick != prev.tick + 1 or step.before != prev.after:
            raise ValueError("The realized state must be the next decision's initial state")
    elif step.tick != 0:
        raise ValueError("A journal must begin at its first decision")
    return (*journal, step)
