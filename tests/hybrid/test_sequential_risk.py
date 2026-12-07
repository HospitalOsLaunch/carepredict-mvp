"""Selected-plan final checks: frozen decisions, exact bounds and budget replay."""

from __future__ import annotations

import copy
import json
import math
from dataclasses import asdict, replace
from typing import Any

import pytest

from hospitalos.latent_world.risk_bounds import bulletin_risk, upper_bound
from hospitalos.latent_world.sequential_risk import (
    NominationToken,
    PredictiveProbability,
    RiskStatement,
    RobustRiskEnvelope,
    SampleProvenance,
    SequentialRiskBudget,
    SequentialRiskLedger,
    StatementOutcomes,
    VerificationBatch,
    VerificationRecord,
    content_hash,
    freeze_nomination,
    qualify_selected_plan,
)


def _statements(units: int = 3, references: int = 1) -> tuple[RiskStatement, ...]:
    return tuple(
        RiskStatement(f"unit-{unit}", f"reference-{reference}", "large_loss", 0.05)
        for unit in range(units)
        for reference in range(references)
    )


def _freeze(
    ledger: SequentialRiskLedger | None = None,
    *,
    n: int = 134,
    step: int = 0,
    references: int = 1,
    selection: tuple[SampleProvenance, ...] = (),
) -> tuple[NominationToken, SequentialRiskLedger]:
    if ledger is None:
        ledger = SequentialRiskLedger("site-a", "shift-1")
    return freeze_nomination(
        ledger,
        bulletin_id=f"bulletin-{step}",
        step_index=step,
        plan_hash=content_hash({"plan": "chosen", "step": step}),
        model_hash=content_hash({"model": "version-1"}),
        bulletin_hash=content_hash({"state": "as-of", "step": step}),
        statements=_statements(references=references),
        fixed_samples=n,
        selection_provenance=selection,
    )


def _batch(token: NominationToken, *, k: int = 0, stream: str | None = None) -> VerificationBatch:
    n = token.fixed_samples
    return VerificationBatch(
        token.site_id,
        token.shift_id,
        token.bulletin_id,
        token.nomination_hash,
        SampleProvenance(
            stream or f"verification-{token.step_index}",
            tuple(f"draw-{index}" for index in range(n)),
            content_hash({"generator": "version-1"}),
        ),
        tuple(
            StatementOutcomes(statement.statement_id, (True,) * k + (False,) * (n - k))
            for statement in token.statements
        ),
    )


@pytest.mark.parametrize("references,minimum", [(1, 134), (2, 148)])
def test_final_verifier_keeps_units_references_and_sixteen_stages(
    references: int, minimum: int
) -> None:
    for n, qualifies in ((minimum - 1, False), (minimum, True)):
        token, ledger = _freeze(n=n, references=references)
        result, updated = qualify_selected_plan(token, _batch(token), ledger)
        expected = 1 - (0.05 / (16 * 3 * references)) ** (1 / n)
        assert result.family_size == 3 * references
        assert result.within_bound is qualifies
        assert all(
            bound.upper_probability_bound == pytest.approx(expected)
            for bound in result.local_bounds
        )
        assert result.risk_scope == "local_event"
        assert result.coverage_scope == "shift_simultaneous"
        assert result.policy_risk_qualified is False
        assert ledger.alpha_spent == 0
        assert updated.alpha_spent == pytest.approx(0.05 / 16)


@pytest.mark.parametrize(
    "family,minimum,expected",
    [
        (117, 206, 0.15171531262862503),
        (234, 219, 0.16085302408874202),
    ],
)
def test_complete_menu_reference_counts_have_distinct_analytic_costs(
    family: int, minimum: int, expected: float
) -> None:
    alpha = 0.05 / (16 * family)
    assert upper_bound(0, 64, alpha) == pytest.approx(expected)
    assert upper_bound(0, minimum - 1, alpha) > 0.05
    assert upper_bound(0, minimum, alpha) <= 0.05


def test_full_shift_spends_at_most_frozen_alpha_and_replay_spends_nothing() -> None:
    ledger = SequentialRiskLedger("site-a", "shift-1")
    for step in range(16):
        token, ledger = _freeze(ledger, step=step)
        assert len(ledger.records) == step
        batch = _batch(token)
        result, ledger = qualify_selected_plan(token, batch, ledger)
        replay, unchanged = qualify_selected_plan(token, batch, ledger)
        assert replay is result
        assert unchanged is ledger
        assert len(ledger.records) == step + 1
        assert ledger.alpha_spent <= ledger.budget.alpha
        assert math.fsum(bound.alpha for bound in result.local_bounds) == pytest.approx(
            result.alpha_spent
        )
    assert ledger.alpha_spent == pytest.approx(0.05)
    with pytest.raises(ValueError, match="outside"):
        _freeze(ledger, step=16)


def test_weighted_budget_is_fixed_before_outcomes() -> None:
    budget = SequentialRiskBudget(alpha=0.1, steps=2, step_weights=(0.2, 0.3))
    token, ledger = _freeze(SequentialRiskLedger("site-a", "shift-1", budget))
    result, ledger = qualify_selected_plan(token, _batch(token, k=100), ledger)
    assert not result.within_bound
    assert result.alpha_spent == pytest.approx(0.02)
    assert ledger.alpha_spent == pytest.approx(0.02)
    with pytest.raises(ValueError, match="budget"):
        replace(ledger, budget=SequentialRiskBudget(alpha=0.2, steps=2))


def test_same_bulletin_nomination_is_idempotent_but_cannot_change_plan_or_counts() -> None:
    token, ledger = _freeze()
    repeated, unchanged = _freeze(ledger)
    assert repeated == token and unchanged is ledger
    with pytest.raises(ValueError, match="cannot be replaced"):
        _freeze(ledger, n=200)
    with pytest.raises(ValueError, match="cannot be replaced"):
        freeze_nomination(
            ledger,
            bulletin_id=token.bulletin_id,
            step_index=0,
            plan_hash=content_hash({"other": "plan"}),
            model_hash=token.model_hash,
            bulletin_hash=token.bulletin_hash,
            statements=token.statements,
            fixed_samples=134,
        )


@pytest.mark.parametrize("field_name", ["plan_hash", "model_hash", "bulletin_hash"])
def test_copied_token_cannot_change_committed_inputs(field_name: str) -> None:
    token, ledger = _freeze()
    change: dict[str, Any] = {field_name: content_hash({"changed": field_name})}
    altered = replace(token, **change)
    with pytest.raises(ValueError, match="frozen"):
        qualify_selected_plan(altered, _batch(altered), ledger)


def test_foreign_sites_and_shifts_fail_before_replay() -> None:
    token, ledger = _freeze()
    batch = _batch(token)
    _, ledger = qualify_selected_plan(token, batch, ledger)
    for field_name in ("site_id", "shift_id"):
        change: dict[str, Any] = {field_name: "foreign"}
        with pytest.raises(ValueError, match="Foreign"):
            qualify_selected_plan(token, replace(batch, **change), ledger)
        with pytest.raises(ValueError, match="Foreign"):
            replace(ledger, **change)


def test_recorded_sample_ids_cannot_be_reused_with_new_results_or_provenance() -> None:
    token, ledger = _freeze()
    batch = _batch(token)
    _, ledger = qualify_selected_plan(token, batch, ledger)
    for changed in (
        _batch(token, k=1),
        _batch(token, stream="renamed-stream"),
        replace(batch, provenance=replace(batch.provenance, generator_hash=content_hash("other"))),
    ):
        with pytest.raises(ValueError, match="cannot change"):
            qualify_selected_plan(token, changed, ledger)


def test_selection_verification_and_later_stages_cannot_share_recorded_streams() -> None:
    selection = SampleProvenance("selection-0", ("draw-0",), content_hash("generator"))
    token, ledger = _freeze(selection=(selection,))
    with pytest.raises(ValueError, match="already used"):
        qualify_selected_plan(token, _batch(token, stream="selection-0"), ledger)
    _, ledger = qualify_selected_plan(token, _batch(token), ledger)
    next_token, next_ledger = _freeze(ledger, step=1)
    with pytest.raises(ValueError, match="already used"):
        qualify_selected_plan(next_token, _batch(next_token, stream="verification-0"), next_ledger)
    with pytest.raises(ValueError, match="relabelled"):
        _freeze(ledger, step=1, selection=(replace(selection, stream_id="verification-0"),))


def test_incomplete_family_and_optional_stopping_are_rejected_without_spending() -> None:
    token, ledger = _freeze()
    batch = _batch(token)
    with pytest.raises(ValueError, match="entire"):
        qualify_selected_plan(token, replace(batch, outcomes=batch.outcomes[:-1]), ledger)
    shorter = replace(batch.provenance, sample_ids=batch.provenance.sample_ids[:-1])
    with pytest.raises(ValueError, match="exactly"):
        qualify_selected_plan(token, replace(batch, provenance=shorter), ledger)
    with pytest.raises(ValueError, match="one outcome"):
        qualify_selected_plan(
            token,
            replace(
                batch,
                outcomes=tuple(
                    replace(row, exceedances=row.exceedances[:-1]) for row in batch.outcomes
                ),
            ),
            ledger,
        )
    assert ledger.alpha_spent == 0 and not ledger.records
    with pytest.raises(ValueError, match="complete"):
        replace(token, statements=_statements(references=2)[:-1])


def test_ledger_roundtrip_revalidates_hashes_and_replays_without_spending() -> None:
    token, ledger = _freeze()
    batch = _batch(token)
    original, ledger = qualify_selected_plan(token, batch, ledger)
    payload = json.loads(json.dumps(ledger.to_dict()))
    restored = SequentialRiskLedger.from_dict(payload)
    replay, unchanged = qualify_selected_plan(token, batch, restored)
    assert restored == ledger and replay == original and unchanged is restored
    assert restored.alpha_spent == ledger.alpha_spent
    tampered = copy.deepcopy(payload)
    tampered["verifications"][0]["outcomes"][0]["exceedances"][0] = True
    with pytest.raises(ValueError, match="content hash"):
        SequentialRiskLedger.from_dict(tampered)
    tampered = copy.deepcopy(payload)
    tampered["nominations"][0]["plan_hash"] = content_hash("different")
    with pytest.raises(ValueError, match="content hash"):
        SequentialRiskLedger.from_dict(tampered)
    with pytest.raises(ValueError, match="schema"):
        SequentialRiskLedger.from_dict({**payload, "alpha_spent": 0})


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -1.0, 1.1])
def test_nonfinite_boolean_and_invalid_probabilities_are_rejected(bad: Any) -> None:
    with pytest.raises(ValueError):
        PredictiveProbability("loss", bad, "target_population")
    with pytest.raises(ValueError):
        RobustRiskEnvelope("loss", 0.0, bad, ("normal", "saturation"))
    with pytest.raises(ValueError):
        RiskStatement("unit", "reference", "loss", bad)
    with pytest.raises(ValueError):
        SequentialRiskBudget(alpha=bad)


@pytest.mark.parametrize("bad", [True, False, 0, -1, 1.5, float("nan"), float("inf")])
def test_invalid_fixed_counts_are_rejected(bad: Any) -> None:
    with pytest.raises(ValueError):
        _freeze(n=bad)


def test_duplicate_ids_numeric_outcomes_and_overspent_budgets_are_rejected() -> None:
    with pytest.raises(ValueError, match="unique"):
        SampleProvenance("stream", ("same", "same"), content_hash("generator"))
    with pytest.raises(ValueError, match="booleans"):
        StatementOutcomes(content_hash("statement"), (0, 1))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most one"):
        SequentialRiskBudget(steps=2, step_weights=(0.7, 0.4))
    with pytest.raises(ValueError):
        SequentialRiskBudget(steps=True)
    with pytest.raises(ValueError):
        SequentialRiskBudget(steps=17)
    with pytest.raises(ValueError):
        content_hash({"nonfinite": float("nan")})


def test_probability_envelope_and_bound_are_explicitly_different_objects() -> None:
    predicted = PredictiveProbability("large_loss", 0.05, "deployment_mixture")
    robust = RobustRiskEnvelope("large_loss", 0.02, 0.12, ("normal", "saturation"))
    token, ledger = _freeze()
    result, _ = qualify_selected_plan(token, _batch(token), ledger)
    bound = result.local_bounds[0]
    assert len({predicted.kind, robust.kind, bound.kind}) == 3
    assert "alpha" not in asdict(robust)
    assert "probability" not in asdict(robust)
    assert bound.observed_frequency == 0
    assert bound.upper_probability_bound > 0


def test_direct_python_ledger_construction_cannot_forge_a_qualification() -> None:
    token, ledger = _freeze(n=64)
    batch = _batch(token)
    result, ledger = qualify_selected_plan(token, batch, ledger)
    assert not result.within_bound
    forged_bounds = tuple(
        replace(bound, qualification="within_bound", upper_probability_bound=0.0)
        for bound in result.local_bounds
    )
    forged = VerificationRecord(batch, replace(result, local_bounds=forged_bounds))
    with pytest.raises(ValueError, match="does not match"):
        replace(ledger, records=(forged,))
    with pytest.raises(ValueError, match="Foreign"):
        replace(ledger, records=(VerificationRecord(replace(batch, site_id="foreign"), result),))


def test_historical_bulletin_default_is_unchanged() -> None:
    before = bulletin_risk(
        0,
        64,
        comparisons=117,
        tolerance=0.05,
        same_plan=False,
        mean_above_limit=False,
    )
    assert before["upper_probability_bound"] == pytest.approx(0.11415854094343791)
    assert before["qualification"] == "insufficient_evidence"
    assert set(before) == {
        "samples",
        "exceedances",
        "upper_probability_bound",
        "qualification",
        "mean_above_limit",
    }
