"""Explicit, immutable research ledger for selected-plan Monte Carlo verification.

This module does not run a simulator, sample a model, or write a registry. A caller
first records a nomination with ``freeze_nomination``, then provides a fresh,
fixed-size ``VerificationBatch`` to ``qualify_selected_plan``. Persist the returned
ledger explicitly. Replaying a recorded batch returns the same result and ledger.

The error budget controls simultaneous *local* confidence statements across a
shift. It does not bound the probability of a loss somewhere in that shift, prove
causal validity, or turn a robust score into a predictive probability. The caller
must provide iid Bernoulli draws conditional on the frozen state/plan, generated
without looking at the verification outcomes during nomination. Provenance hashes
detect recorded reuse and alteration; identifiers cannot prove those assumptions.

Example (one event, three units, one reference)::

    budget = SequentialRiskBudget(alpha=0.05, steps=16)
    ledger = SequentialRiskLedger("site-a", "shift-1", budget)
    statements = tuple(RiskStatement(u, "maintain", "large_loss", 0.05)
                       for u in ("u1", "u2", "u3"))
    token, ledger = freeze_nomination(
        ledger, bulletin_id="b0", step_index=0,
        plan_hash=content_hash({"plan": "chosen"}),
        model_hash=content_hash({"model": "frozen"}),
        bulletin_hash=content_hash({"state": "as-of"}),
        statements=statements, fixed_samples=134,
    )
    batch = VerificationBatch(
        "site-a", "shift-1", "b0", token.nomination_hash,
        SampleProvenance("verification-b0", tuple(str(i) for i in range(134)),
                         content_hash({"generator": "version-1"})),
        tuple(StatementOutcomes(s.statement_id, (False,) * 134) for s in statements),
    )
    result, ledger = qualify_selected_plan(token, batch, ledger)
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from numbers import Integral, Real
from typing import Any, Literal

from hospitalos.latent_world.risk_bounds import upper_bound

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SCHEMA = "hospitalos.sequential-risk.v1"


def _name(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a nonempty, unpadded string")
    return value


def _digest(value: str, label: str) -> str:
    if not isinstance(value, str) or _HASH.fullmatch(value) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256 digest")
    return value


def _integer(value: int, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return int(value)


def _probability(value: float, label: str, *, open_interval: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite probability, not a boolean")
    converted = float(value)
    valid = 0 < converted < 1 if open_interval else 0 <= converted <= 1
    if not valid:
        raise ValueError(f"{label} is outside its probability interval")
    return converted


def _json_value(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Hash inputs must not contain nonfinite numbers")
        return value
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("Hash object keys must be strings")
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    raise ValueError("Hash inputs must contain only JSON values")


def content_hash(value: object) -> str:
    """Canonical content address; not a signature or proof of independence."""
    encoded = json.dumps(
        _json_value(value), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class PredictiveProbability:
    """A probability for an explicitly named prediction population/estimand."""

    event_id: str
    probability: float
    estimand: str
    kind: Literal["predictive_probability"] = field(default="predictive_probability", init=False)

    def __post_init__(self) -> None:
        _name(self.event_id, "event_id")
        _name(self.estimand, "estimand")
        object.__setattr__(self, "probability", _probability(self.probability, "probability"))


@dataclass(frozen=True)
class RobustRiskEnvelope:
    """Extrema across modelled regimes, without a confidence-coverage claim."""

    event_id: str
    lower: float
    upper: float
    regime_ids: tuple[str, ...]
    kind: Literal["robust_envelope"] = field(default="robust_envelope", init=False)

    def __post_init__(self) -> None:
        _name(self.event_id, "event_id")
        lower = _probability(self.lower, "lower")
        upper = _probability(self.upper, "upper")
        regimes = tuple(_name(item, "regime_id") for item in self.regime_ids)
        if lower > upper or not regimes or len(set(regimes)) != len(regimes):
            raise ValueError("Invalid robust envelope or regime identities")
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)
        object.__setattr__(self, "regime_ids", regimes)


@dataclass(frozen=True)
class SequentialRiskBudget:
    """Precommitted error allocation over at most sixteen decision stages."""

    alpha: float = 0.05
    steps: int = 16
    step_weights: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        alpha = _probability(self.alpha, "alpha", open_interval=True)
        steps = _integer(self.steps, "steps", minimum=1)
        if steps > 16:
            raise ValueError("This research contract supports at most 16 stages")
        weights = (
            tuple(1 / steps for _ in range(steps))
            if self.step_weights is None
            else tuple(_probability(value, "step weight") for value in self.step_weights)
        )
        if len(weights) != steps or math.fsum(weights) > 1:
            raise ValueError("Stage weights must match steps and sum to at most one")
        if any(alpha * weight <= 0 for weight in weights):
            raise ValueError("Each stage must have a positive representable error allocation")
        object.__setattr__(self, "alpha", alpha)
        object.__setattr__(self, "steps", steps)
        object.__setattr__(self, "step_weights", weights)

    def alpha_for_step(self, step_index: int) -> float:
        step = _integer(step_index, "step_index")
        if step >= self.steps or self.step_weights is None:
            raise ValueError("Decision stage is outside the frozen budget")
        return self.alpha * self.step_weights[step]

    @property
    def budget_hash(self) -> str:
        return content_hash(asdict(self))


@dataclass(frozen=True)
class RiskStatement:
    unit_id: str
    reference_id: str
    event_id: str
    tolerance: float

    def __post_init__(self) -> None:
        for key in ("unit_id", "reference_id", "event_id"):
            _name(getattr(self, key), key)
        object.__setattr__(self, "tolerance", _probability(self.tolerance, "tolerance"))

    @property
    def statement_id(self) -> str:
        return content_hash([self.unit_id, self.reference_id, self.event_id])


@dataclass(frozen=True)
class SampleProvenance:
    """Runner-supplied RNG stream identity and individual draw identities."""

    stream_id: str
    sample_ids: tuple[str, ...]
    generator_hash: str

    def __post_init__(self) -> None:
        _name(self.stream_id, "stream_id")
        _digest(self.generator_hash, "generator_hash")
        samples = tuple(_name(value, "sample_id") for value in self.sample_ids)
        if not samples or len(set(samples)) != len(samples):
            raise ValueError("Sample identities must be nonempty and unique within a stream")
        object.__setattr__(self, "sample_ids", samples)

    @property
    def provenance_hash(self) -> str:
        return content_hash(asdict(self))


@dataclass(frozen=True)
class NominationToken:
    site_id: str
    shift_id: str
    bulletin_id: str
    step_index: int
    plan_hash: str
    model_hash: str
    bulletin_hash: str
    budget_hash: str
    statements: tuple[RiskStatement, ...]
    fixed_samples: int
    selection_provenance: tuple[SampleProvenance, ...] = ()

    def __post_init__(self) -> None:
        for key in ("site_id", "shift_id", "bulletin_id"):
            _name(getattr(self, key), key)
        for key in ("plan_hash", "model_hash", "bulletin_hash", "budget_hash"):
            _digest(getattr(self, key), key)
        object.__setattr__(self, "step_index", _integer(self.step_index, "step_index"))
        object.__setattr__(
            self, "fixed_samples", _integer(self.fixed_samples, "fixed_samples", minimum=1)
        )
        if not self.statements or any(not isinstance(s, RiskStatement) for s in self.statements):
            raise ValueError("A nomination needs a nonempty family of RiskStatement objects")
        statements = tuple(sorted(self.statements, key=lambda statement: statement.statement_id))
        keys = {(s.unit_id, s.reference_id, s.event_id) for s in statements}
        full_family = {
            (unit, reference, event)
            for unit in {s.unit_id for s in statements}
            for reference in {s.reference_id for s in statements}
            for event in {s.event_id for s in statements}
        }
        if len(keys) != len(statements) or keys != full_family:
            raise ValueError(
                "Freeze the complete unit x reference x event family, without duplicates"
            )
        selection = tuple(self.selection_provenance)
        if any(not isinstance(item, SampleProvenance) for item in selection):
            raise ValueError("Invalid selection provenance")
        if len({item.stream_id for item in selection}) != len(selection):
            raise ValueError("Repeated selection stream identity")
        object.__setattr__(self, "statements", statements)
        object.__setattr__(self, "selection_provenance", selection)

    @property
    def nomination_hash(self) -> str:
        return content_hash(asdict(self))


@dataclass(frozen=True)
class StatementOutcomes:
    statement_id: str
    exceedances: tuple[bool, ...]

    def __post_init__(self) -> None:
        _digest(self.statement_id, "statement_id")
        outcomes = tuple(self.exceedances)
        if not outcomes or any(type(value) is not bool for value in outcomes):
            raise ValueError("Exceedance outcomes must be explicit booleans, one per draw")
        object.__setattr__(self, "exceedances", outcomes)


@dataclass(frozen=True)
class VerificationBatch:
    site_id: str
    shift_id: str
    bulletin_id: str
    nomination_hash: str
    provenance: SampleProvenance
    outcomes: tuple[StatementOutcomes, ...]

    def __post_init__(self) -> None:
        for key in ("site_id", "shift_id", "bulletin_id"):
            _name(getattr(self, key), key)
        _digest(self.nomination_hash, "nomination_hash")
        if not isinstance(self.provenance, SampleProvenance):
            raise ValueError("Invalid verification provenance")
        if not self.outcomes or any(
            not isinstance(row, StatementOutcomes) for row in self.outcomes
        ):
            raise ValueError("Invalid verification outcomes")
        outcomes = tuple(sorted(self.outcomes, key=lambda row: row.statement_id))
        if len({row.statement_id for row in outcomes}) != len(outcomes):
            raise ValueError("Repeated verification statement")
        object.__setattr__(self, "outcomes", outcomes)

    @property
    def batch_hash(self) -> str:
        return content_hash(asdict(self))


@dataclass(frozen=True)
class LocalRiskBound:
    statement: RiskStatement
    samples: int
    exceedances: int
    observed_frequency: float
    upper_probability_bound: float
    alpha: float
    qualification: Literal["within_bound", "observed_above_limit", "insufficient_evidence"]
    kind: Literal["monte_carlo_upper_bound"] = field(default="monte_carlo_upper_bound", init=False)


@dataclass(frozen=True)
class SelectedPlanQualification:
    nomination_hash: str
    batch_hash: str
    local_bounds: tuple[LocalRiskBound, ...]
    alpha_spent: float
    family_size: int
    risk_scope: Literal["local_event"] = field(default="local_event", init=False)
    coverage_scope: Literal["shift_simultaneous"] = field(default="shift_simultaneous", init=False)
    policy_risk_qualified: Literal[False] = field(default=False, init=False)

    @property
    def within_bound(self) -> bool:
        return all(bound.qualification == "within_bound" for bound in self.local_bounds)


@dataclass(frozen=True)
class VerificationRecord:
    batch: VerificationBatch
    result: SelectedPlanQualification


@dataclass(frozen=True)
class SequentialRiskLedger:
    site_id: str
    shift_id: str
    budget: SequentialRiskBudget = field(default_factory=SequentialRiskBudget)
    nominations: tuple[NominationToken, ...] = ()
    records: tuple[VerificationRecord, ...] = ()

    def __post_init__(self) -> None:
        _name(self.site_id, "site_id")
        _name(self.shift_id, "shift_id")
        if not isinstance(self.budget, SequentialRiskBudget):
            raise ValueError("Invalid sequential error budget")
        object.__setattr__(self, "nominations", tuple(self.nominations))
        object.__setattr__(self, "records", tuple(self.records))
        if len(self.nominations) > self.budget.steps:
            raise ValueError("Too many nominations for the frozen decision stages")
        if len({token.step_index for token in self.nominations}) != len(self.nominations):
            raise ValueError("A decision stage cannot be nominated twice")
        if len({token.bulletin_id for token in self.nominations}) != len(self.nominations):
            raise ValueError("A bulletin cannot be nominated twice")
        for token in self.nominations:
            _check_scope(token.site_id, token.shift_id, self)
            self.budget.alpha_for_step(token.step_index)
            if token.budget_hash != self.budget.budget_hash:
                raise ValueError("Nomination does not match the frozen error budget")
        hashes = {token.nomination_hash for token in self.nominations}
        if any(record.batch.nomination_hash not in hashes for record in self.records):
            raise ValueError("Verification record has no frozen nomination")
        if len({r.batch.nomination_hash for r in self.records}) != len(self.records):
            raise ValueError("Nomination has multiple verification records")
        by_hash = {token.nomination_hash: token for token in self.nominations}
        reserved_streams = {
            item.stream_id for token in self.nominations for item in token.selection_provenance
        }
        for record in self.records:
            _check_scope(record.batch.site_id, record.batch.shift_id, self)
            if record.batch.provenance.stream_id in reserved_streams:
                raise ValueError("Recorded verification stream was reused")
            reserved_streams.add(record.batch.provenance.stream_id)
            expected = _calculate_qualification(
                by_hash[record.batch.nomination_hash], record.batch, self.budget
            )
            if record.result != expected:
                raise ValueError(
                    "Stored qualification does not match its verified batch and budget"
                )

    @property
    def alpha_spent(self) -> float:
        verified = {record.batch.nomination_hash for record in self.records}
        return math.fsum(
            self.budget.alpha_for_step(token.step_index)
            for token in self.nominations
            if token.nomination_hash in verified
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe replay log. Derived bounds are recomputed when it is loaded."""
        return {
            "schema": _SCHEMA,
            "site_id": self.site_id,
            "shift_id": self.shift_id,
            "budget": asdict(self.budget),
            "nominations": [
                {**asdict(token), "nomination_hash": token.nomination_hash}
                for token in self.nominations
            ],
            "verifications": [
                {**asdict(record.batch), "batch_hash": record.batch.batch_hash}
                for record in self.records
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SequentialRiskLedger:
        """Revalidate scope, counts, provenance and alpha; never trust stored bounds."""
        expected = {"schema", "site_id", "shift_id", "budget", "nominations", "verifications"}
        if set(data) != expected or data["schema"] != _SCHEMA:
            raise ValueError("Unknown sequential ledger schema or fields")
        try:
            ledger = cls(data["site_id"], data["shift_id"], SequentialRiskBudget(**data["budget"]))
            for raw in data["nominations"]:
                token_data = dict(raw)
                expected_hash = token_data.pop("nomination_hash")
                token_data["statements"] = tuple(RiskStatement(**s) for s in raw["statements"])
                token_data["selection_provenance"] = tuple(
                    SampleProvenance(**p) for p in raw["selection_provenance"]
                )
                token = NominationToken(**token_data)
                if token.nomination_hash != expected_hash:
                    raise ValueError("Stored nomination content hash does not match")
                ledger = _register_nomination(ledger, token)
            for raw in data["verifications"]:
                batch_data = dict(raw)
                expected_hash = batch_data.pop("batch_hash")
                batch_data["provenance"] = SampleProvenance(**raw["provenance"])
                batch_data["outcomes"] = tuple(StatementOutcomes(**row) for row in raw["outcomes"])
                batch = VerificationBatch(**batch_data)
                if batch.batch_hash != expected_hash:
                    raise ValueError("Stored verification content hash does not match")
                token = next(
                    token
                    for token in ledger.nominations
                    if token.nomination_hash == batch.nomination_hash
                )
                _, ledger = qualify_selected_plan(token, batch, ledger)
            return ledger
        except (KeyError, TypeError, StopIteration, AttributeError) as error:
            raise ValueError("Malformed sequential risk ledger") from error


def _check_scope(site_id: str, shift_id: str, ledger: SequentialRiskLedger) -> None:
    if (site_id, shift_id) != (ledger.site_id, ledger.shift_id):
        raise ValueError("Foreign site or shift in sequential risk evidence")


def _register_nomination(
    ledger: SequentialRiskLedger, token: NominationToken
) -> SequentialRiskLedger:
    _check_scope(token.site_id, token.shift_id, ledger)
    if token.budget_hash != ledger.budget.budget_hash:
        raise ValueError("Nomination error budget changed")
    ledger.budget.alpha_for_step(token.step_index)
    for existing in ledger.nominations:
        if existing.bulletin_id == token.bulletin_id or existing.step_index == token.step_index:
            if existing == token:
                return ledger
            raise ValueError("Frozen bulletin or decision stage cannot be replaced")
    verification_streams = {record.batch.provenance.stream_id for record in ledger.records}
    if verification_streams & {item.stream_id for item in token.selection_provenance}:
        raise ValueError("A recorded verification stream cannot be relabelled for selection")
    return replace(ledger, nominations=(*ledger.nominations, token))


def freeze_nomination(
    ledger: SequentialRiskLedger,
    *,
    bulletin_id: str,
    step_index: int,
    plan_hash: str,
    model_hash: str,
    bulletin_hash: str,
    statements: Sequence[RiskStatement],
    fixed_samples: int,
    selection_provenance: Sequence[SampleProvenance] = (),
) -> tuple[NominationToken, SequentialRiskLedger]:
    """Commit the complete final-check family before verification outcomes exist."""
    token = NominationToken(
        ledger.site_id,
        ledger.shift_id,
        bulletin_id,
        step_index,
        plan_hash,
        model_hash,
        bulletin_hash,
        ledger.budget.budget_hash,
        tuple(statements),
        fixed_samples,
        tuple(selection_provenance),
    )
    return token, _register_nomination(ledger, token)


def qualify_selected_plan(
    token: NominationToken,
    batch: VerificationBatch,
    ledger: SequentialRiskLedger,
) -> tuple[SelectedPlanQualification, SequentialRiskLedger]:
    """Verify once, without optional stopping or data-dependent plan replacement.

    ``result.alpha_spent`` is this nomination's allocation, not an incremental
    charge for reading it. ``ledger.alpha_spent`` is the authoritative total.
    A fresh check after a failed final check needs a different, preallocated stage.
    """
    _check_scope(token.site_id, token.shift_id, ledger)
    _check_scope(batch.site_id, batch.shift_id, ledger)
    if token not in ledger.nominations:
        raise ValueError("Nomination must be frozen in this ledger before verification")
    if token.nomination_hash != batch.nomination_hash or token.bulletin_id != batch.bulletin_id:
        raise ValueError("Verification does not match the frozen nomination and bulletin")
    for record in ledger.records:
        if record.batch.nomination_hash == token.nomination_hash:
            if record.batch == batch:
                return record.result, ledger
            raise ValueError("Recorded verification cannot change draws, outcomes or provenance")
    forbidden_streams = {
        item.stream_id
        for nomination in ledger.nominations
        for item in nomination.selection_provenance
    } | {record.batch.provenance.stream_id for record in ledger.records}
    if batch.provenance.stream_id in forbidden_streams:
        raise ValueError("Verification stream was already used for selection or verification")
    result = _calculate_qualification(token, batch, ledger.budget)
    return result, replace(ledger, records=(*ledger.records, VerificationRecord(batch, result)))


def _calculate_qualification(
    token: NominationToken, batch: VerificationBatch, budget: SequentialRiskBudget
) -> SelectedPlanQualification:
    """Recompute derived evidence, also validating direct Python ledger construction."""
    if (
        batch.nomination_hash != token.nomination_hash
        or batch.bulletin_id != token.bulletin_id
        or batch.site_id != token.site_id
        or batch.shift_id != token.shift_id
    ):
        raise ValueError("Verification does not match its frozen nomination")
    n = token.fixed_samples
    if len(batch.provenance.sample_ids) != n:
        raise ValueError("Verification must use exactly the precommitted number of draws")
    outcomes = {row.statement_id: row.exceedances for row in batch.outcomes}
    if set(outcomes) != {statement.statement_id for statement in token.statements}:
        raise ValueError("Verification must cover the entire precommitted family")
    if any(len(values) != n for values in outcomes.values()):
        raise ValueError("Every local statement needs one outcome per precommitted draw")
    alpha_step = budget.alpha_for_step(token.step_index)
    alpha_local = alpha_step / len(token.statements)
    bounds = []
    for statement in token.statements:
        k = sum(outcomes[statement.statement_id])
        upper = upper_bound(k, n, alpha_local)
        status: Literal["within_bound", "observed_above_limit", "insufficient_evidence"]
        if k / n > statement.tolerance:
            status = "observed_above_limit"
        elif upper <= statement.tolerance:
            status = "within_bound"
        else:
            status = "insufficient_evidence"
        bounds.append(LocalRiskBound(statement, n, k, k / n, upper, alpha_local, status))
    return SelectedPlanQualification(
        token.nomination_hash, batch.batch_hash, tuple(bounds), alpha_step, len(token.statements)
    )
