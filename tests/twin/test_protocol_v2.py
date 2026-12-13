"""Protocol of the preregistered bench v2: site profiles, rule registry and best rule, rollout
oracle, per-episode paired data, cluster statistics and the pooled campaign."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hospitalos.twin import pipeline
from hospitalos.twin.__main__ import main
from hospitalos.twin.augment import Episode, replay_episode, stressed_replay
from hospitalos.twin.calibrate import RecordSet, observed_occupancy, to_records
from hospitalos.twin.contract import load_export, require_pseudonymized, write_export
from hospitalos.twin.demo_export import PROFILES, generate
from hospitalos.twin.env import (
    DigitalTwin,
    Policy,
    TwinConfig,
    TwinState,
    counterfactual_returns,
    usual_practice,
)
from hospitalos.twin.evaluate import (
    MISSPECIFICATIONS,
    T975,
    applicable_overrides,
    cluster_test,
    holm,
    oracle,
    paired_evaluation,
    sensitivity,
    student_p_value,
)
from hospitalos.twin.pipeline import (
    BEST_RULE,
    MAIN,
    PRIMARY_CRITERION,
    VARIANTS,
    CampaignConfig,
    PipelineConfig,
    RuleFamily,
    demo_chain,
    fidelity_gate,
    parameter_grid,
    pool_campaign,
    prepare,
    render_campaign,
    rule_families,
    tune_rules,
)
from hospitalos.twin.policy import PolicyFactory, expert_rule, hosting_rule
from hospitalos.twin.pseudonymize import PseudonymizationPolicy, Pseudonymizer
from hospitalos.twin.sdpo import SDPOConfig

from .conftest import KEY

PREREGISTRATION = Path(__file__).resolve().parents[2] / "docs/twin/PREREGISTRATION_BANC_V2.md"
TINY_SDPO = SDPOConfig(iterations=1, episodes_per_iteration=1, horizon_h=24, feedback_every_h=12)


def _short(episode: Episode, hours: int, decision_h: int) -> Episode:
    """The first `hours` of an episode, policies acting during the first `decision_h`."""
    return replace(
        episode,
        arrivals=episode.arrivals[:hours],
        capacity=episode.capacity[:, :hours],
        warmup_h=0,
        label=f"{episode.label}:{hours}h",
        decision_end_h=decision_h,
    )


def _reward(episode: Episode, factory: PolicyFactory, config: TwinConfig) -> float:
    twin = DigitalTwin(episode, config)
    state = twin.reset()
    twin.rollout(state, factory(twin))
    twin.check(state)
    return float(state.totals["reward"])


# -- statistics -----------------------------------------------------------------------------
def test_student_p_values_match_closed_forms() -> None:
    for t in (0.3, 1.0, 2.0, 5.0):
        assert student_p_value(t, 1) == pytest.approx(1 - 2 / math.pi * math.atan(t), abs=1e-12)
        assert student_p_value(-t, 2) == pytest.approx(1 - t / math.sqrt(2 + t * t), abs=1e-12)
        u = t / math.sqrt(3)
        cdf3 = 0.5 + (u / (1 + u * u) + math.atan(u)) / math.pi
        assert student_p_value(t, 3) == pytest.approx(2 * (1 - cdf3), abs=1e-12)
    assert student_p_value(0.0, 7) == 1.0
    for df in (1, 4, 8, 15, 30):  # the tabulated 97.5 % quantiles give p = 0.05
        assert student_p_value(T975[df - 1], df) == pytest.approx(0.05, abs=1e-4)


def test_cluster_interval_matches_a_hand_computation() -> None:
    result = cluster_test([1.0, 2.0, 3.0, 4.0])
    sd = math.sqrt(5 / 3)  # sum of squared deviations 5, three degrees of freedom
    half = 3.182 * sd / 2
    assert result["clusters"] == 4 and result["mean"] == 2.5
    assert result["sd"] == pytest.approx(sd)
    assert result["ci95"] == pytest.approx([2.5 - half, 2.5 + half])
    u = (2.5 / (sd / 2)) / math.sqrt(3)  # t = sqrt(15), closed form of the t3 CDF
    assert result["p_value"] == pytest.approx(
        2 * (1 - 0.5 - (u / (1 + u * u) + math.atan(u)) / math.pi), abs=1e-12
    )
    single = cluster_test([3.0])
    assert single["ci95"] == [None, None] and single["p_value"] is None
    flat = cluster_test([2.0, 2.0, 2.0])
    assert flat["ci95"] == [2.0, 2.0] and flat["p_value"] is None


def test_holm_step_down_matches_a_hand_computation() -> None:
    result = holm({"a": 0.01, "b": 0.04, "c": 0.03})
    # sorted a, c, b: 3 x 0.01 = 0.03; max(0.03, 2 x 0.03) = 0.06; max(0.06, 1 x 0.04) = 0.06
    assert {k: v["p_holm"] for k, v in result.items()} == pytest.approx(
        {"a": 0.03, "c": 0.06, "b": 0.06}
    )
    assert [k for k, v in result.items() if v["reject"]] == ["a"]
    with_missing = holm({"a": 0.01, "b": None})  # undefined test counts as p = 1
    assert with_missing["a"]["p_holm"] == pytest.approx(0.02)
    assert with_missing["b"]["p_holm"] == 1.0 and not with_missing["b"]["reject"]


# -- pooled campaign on synthetic cluster reports ---------------------------------------------
def _block(deltas: dict[str, Sequence[float]]) -> dict[str, Any]:
    """A paired block where the best rule scores 100 and each policy 100 + delta."""
    episodes = len(next(iter(deltas.values())))
    policies = {BEST_RULE: [100.0] * episodes} | {
        name: [100.0 + d for d in values] for name, values in deltas.items()
    }
    return {
        "episodes": episodes,
        "policies": {name: {"reward": {"per_episode": v}} for name, v in policies.items()},
    }


def _cluster(name: str, deltas: dict[str, Sequence[float]], ok: bool = True) -> dict[str, Any]:
    report = {
        "fidelity": {
            "pass": ok,
            "relative_census_mae": 0.02 if ok else 0.4,
            "queue_ratio_twin_over_observed": 0.9,
        },
        "rules": {
            "best": {"family": "regle_hebergement", "params": {"threshold_h": 1}},
            "unregistered_preregistered_families": [],
        },
        "held_out_real_weeks": _block(deltas),
        "misspecification": {},
        "skipped_misspecifications": {},
        "skipped_variants": {},
        "causal_alignment": {},
        "training_protocol": {"continuation": BEST_RULE, "effect_prior": True},
        "oracle_subset": None,
        "outlier_weight_sensitivity": None,
    }
    profile, seed = name.split("_graine")
    return {"cluster": name, "profile": profile, "seed": int(seed), "report": report}


def _pool(clusters: list[dict[str, Any]]) -> dict[str, Any]:
    return pool_campaign(clusters, CampaignConfig(), SDPOConfig(), PipelineConfig())


def test_primary_criterion_pools_cluster_means_and_excludes_failed_fidelity() -> None:
    clusters = [
        _cluster("A_graine0", {MAIN: [4.0, 6.0], "grpo": [1.0, 1.0]}),  # cluster mean 5
        _cluster("A_graine1", {MAIN: [6.0, 8.0], "grpo": [2.0, 4.0]}),  # 7
        _cluster("B_graine0", {MAIN: [9.0, 9.0], "grpo": [0.0, 2.0]}),  # 9
        _cluster("B_graine1", {MAIN: [-500.0, -500.0], "grpo": [0.0, 0.0]}, ok=False),
    ]
    summary = _pool(clusters)
    primary = summary["primary"]
    assert primary["values"] == [5.0, 7.0, 9.0]  # the failed cluster is excluded
    assert summary["excluded"] == [{"cluster": "B_graine1", "reason": "porte de fidélité en échec"}]
    assert [row["retained"] for row in summary["clusters"]] == [True, True, True, False]
    half = 4.303 * 2.0 / math.sqrt(3)  # sd 2 over three clusters, t(0.975, 2) = 4.303
    assert primary["ci95"] == pytest.approx([7 - half, 7 + half])
    assert primary["pass"] and primary["verdict"] == "SUCCES" and primary["degrees_of_freedom"] == 2
    # secondaries: professeur_fige absent -> S2 frozen-teacher and S3 skipped, Holm over four
    secondary = summary["secondary"]
    assert "skipped" in secondary["S2_professeur_fige"] and "skipped" in secondary["S3"]
    tested = {k: v for k, v in secondary.items() if "skipped" not in v}
    assert set(tested) == {"S1", "S2_grpo"}  # sdpo_pur and sc_sdpo absent too
    s1 = tested["S1"]  # hybrid - GRPO per cluster: 5 - 1, 7 - 3, 9 - 1
    assert s1["values"] == [4.0, 4.0, 8.0]
    expected = holm({k: v["p_value"] for k, v in tested.items()})
    assert {k: v["p_holm"] for k, v in tested.items()} == {
        k: v["p_holm"] for k, v in expected.items()
    }
    assert any("professeur_fige" in line for line in summary["deviations"])
    json.dumps(summary, allow_nan=False)
    text = render_campaign(summary)
    assert "SUCCÈS" in text and "B_graine1" in text
    for line in PRIMARY_CRITERION.splitlines():
        assert line in text


def test_primary_criterion_fails_when_the_interval_reaches_zero() -> None:
    mixed = _pool(
        [
            _cluster("A_graine0", {MAIN: [-1.0]}),
            _cluster("A_graine1", {MAIN: [5.0]}),
            _cluster("A_graine2", {MAIN: [7.0]}),
        ]
    )
    assert mixed["primary"]["ci95"][0] < 0 and not mixed["primary"]["pass"]
    assert mixed["primary"]["verdict"] == "ECHEC"
    assert "pas de preuve" in render_campaign(mixed)
    alone = _pool(
        [_cluster("A_graine0", {MAIN: [50.0]}), _cluster("B_graine0", {MAIN: [9.0]}, ok=False)]
    )
    assert alone["primary"]["clusters"] == 1 and not alone["primary"]["pass"]
    nobody = _pool([_cluster("A_graine0", {MAIN: [50.0]}, ok=False)])
    assert nobody["primary"]["clusters"] == 0 and not nobody["primary"]["pass"]
    json.dumps(nobody, allow_nan=False)


def test_preregistered_criterion_is_quoted_verbatim() -> None:
    assert PRIMARY_CRITERION in PREREGISTRATION.read_text(encoding="utf-8")


# -- rules ----------------------------------------------------------------------------------
def _training_episodes(records: RecordSet, count: int, seed: int) -> list[Episode]:
    prepared_train = records.window(0, 168 * 6)
    factory = pipeline.episode_factory(prepared_train, 0.3, last_week=5)
    return pipeline.make_tuning_episodes(factory, count, seed)


def test_registry_holds_the_preregistered_grids() -> None:
    families = {family.name: family for family in rule_families()}
    for name in ("regle_hebergement", "regle_hebergement_aval"):
        assert [p["threshold_h"] for p in families[name].grid] == [0, 1, 2, 3, 4, 6]
    assert set(families) <= set(pipeline.PREREGISTERED_RULE_FAMILIES)
    if "regle_demande_aval" in families:  # after integration of the bench v2 rules
        assert [p["fraction"] for p in families["regle_demande_aval"].grid] == [
            0.25,
            0.5,
            0.75,
            1.0,
        ]
        assert len(families["regle_combinee"].grid) == 6 * 4
    assert parameter_grid(h=(0, 1), f=(0.5, 1.0)) == (
        {"h": 0, "f": 0.5},
        {"h": 0, "f": 1.0},
        {"h": 1, "f": 0.5},
        {"h": 1, "f": 1.0},
    )


def test_best_rule_is_an_argmax_with_a_declared_deterministic_tie_break(
    records: RecordSet,
) -> None:
    episodes = _training_episodes(records, 2, seed=11)
    config = TwinConfig()

    def same(_: Any) -> PolicyFactory:
        return lambda twin: usual_practice

    families = (
        RuleFamily("premiere", same, parameter_grid(x=(1, 2, 3))),
        RuleFamily("seconde", same, parameter_grid(x=(1, 2))),
    )
    tied = tune_rules(families, episodes, config)  # every grid point behaves identically
    assert (tied.best_family, tied.best_params) == ("premiere", {"x": 3})
    tuned = tune_rules(rule_families(), episodes, config)
    again = tune_rules(rule_families(), episodes, config)
    assert tuned.summary() == again.summary()
    rewards = [
        (point["training_reward"], name)
        for name, entry in tuned.families.items()
        for point in entry["grid"]
    ]
    assert tuned.best_training_reward == max(r for r, _ in rewards)
    best = tuned.families[tuned.best_family]
    assert best["best_params"] == tuned.best_params
    assert _reward(episodes[0], tuned.best_policy, config) == pytest.approx(
        _reward(episodes[0], tuned.policies[tuned.best_family], config)
    )


def test_rules_are_tuned_on_training_episodes_only(
    pseudo_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_episodes: list[Episode] = []
    tuned_on: list[Episode] = []
    real_replay, real_stress, real_tune = replay_episode, stressed_replay, tune_rules

    def replay_spy(*args: Any, **kwargs: Any) -> Episode:
        episode = real_replay(*args, **kwargs)
        test_episodes.append(episode)
        return episode

    def stress_spy(*args: Any, **kwargs: Any) -> Episode:
        episode = real_stress(*args, **kwargs)
        test_episodes.append(episode)
        return episode

    def tune_spy(
        families: Sequence[RuleFamily], episodes: Sequence[Episode], config: TwinConfig
    ) -> pipeline.TunedRules:
        tuned_on.extend(episodes)
        return real_tune(families, episodes, config)

    monkeypatch.setattr("hospitalos.twin.pipeline.replay_episode", replay_spy)
    monkeypatch.setattr("hospitalos.twin.pipeline.stressed_replay", stress_spy)
    monkeypatch.setattr("hospitalos.twin.pipeline.tune_rules", tune_spy)
    config = PipelineConfig(
        test_weeks=2, variants=(), oracle_episodes=0, outlier_weight_grid=(2.0, 6.0)
    )
    report = pipeline.run(pseudo_dir, tmp_path / "out", TINY_SDPO, config, log=lambda _: None)
    assert len(test_episodes) == 4 and len(tuned_on) == 2 * config.tuning_episodes
    assert all(ep.spec["source"] in ("bootstrap", "parametric") for ep in tuned_on)
    assert not {id(ep) for ep in tuned_on} & {id(ep) for ep in test_episodes}
    assert report["held_out_real_weeks"]["baseline"] == BEST_RULE
    assert report["rules"]["tuning_episodes"]["labels"] == [ep.label for ep in tuned_on[:8]]
    weights = report["outlier_weight_sensitivity"]["by_weight"]
    assert not weights["2"]["rules_retuned"] and weights["2"]["trained_for_this_weight"] == [
        "grpo"
    ]  # the main hybrid is reused at the base weight, GRPO was not in the variants
    assert weights["6"]["rules_retuned"]
    assert weights["6"]["trained_for_this_weight"] == [MAIN, "grpo"]
    assert set(weights["6"]["evaluation"]["policies"]) == {
        "pratique_habituelle",
        BEST_RULE,
        MAIN,
        "grpo",
    }


# -- rollout oracle ---------------------------------------------------------------------------
def _previous_oracle(horizon_h: int) -> PolicyFactory:
    """The oracle as it was before the rollout generalisation (usual practice after)."""

    def factory(twin: DigitalTwin) -> Policy:
        def act(state: TwinState) -> int:
            if twin.mask(state).sum() == 1:
                return 0
            return int(np.nanargmax(counterfactual_returns(twin, state, horizon_h)))

        return act

    return factory


def _recorded(episode: Episode, factory: PolicyFactory) -> tuple[list[int], dict[str, float]]:
    twin = DigitalTwin(episode, TwinConfig())
    policy = factory(twin)
    actions: list[int] = []

    def spy(state: TwinState) -> int:
        action = policy(state)
        actions.append(action)
        return action

    state = twin.reset()
    twin.rollout(state, spy)
    return actions, state.totals


def test_rollout_oracle_without_base_is_the_previous_oracle(records: RecordSet) -> None:
    episode = _short(replay_episode(records, 4, 1, tail_h=24), 72, 48)
    assert _recorded(episode, oracle(12)) == _recorded(episode, _previous_oracle(12))


def test_rollout_oracle_improves_on_its_base_rule(records: RecordSet) -> None:
    """Cost improvement (Bertsekas): the twin is deterministic given its exogenous draws and
    the rule is a function of the state, so a rollout whose horizon reaches the episode end
    is at least as good as its base on every episode. With a truncated horizon there is no
    guarantee; the check is then on the mean over the episodes of this replay."""
    config = TwinConfig()
    rule = hosting_rule(1)
    episodes = [_short(replay_episode(records, w, 1), 60, 36) for w in (3, 4, 5)]
    full = [_reward(ep, oracle(10_000, base=rule), config) for ep in episodes]
    base = [_reward(ep, rule, config) for ep in episodes]
    assert all(f >= b - 1e-9 for f, b in zip(full, base, strict=True))
    truncated = [_reward(ep, oracle(24, base=rule), config) for ep in episodes]
    assert np.mean(truncated) >= np.mean(base)


# -- per-episode paired data ----------------------------------------------------------------
def test_per_episode_values_reproduce_the_stored_summaries(records: RecordSet) -> None:
    episodes = [_short(replay_episode(records, w, 1), 48, 24) for w in (3, 4, 5)]
    policies: dict[str, PolicyFactory] = {
        "pratique_habituelle": lambda twin: usual_practice,
        BEST_RULE: hosting_rule(1),
        "regle_aval": expert_rule,
    }
    block = paired_evaluation(episodes, policies, TwinConfig(), baseline=BEST_RULE)
    assert block["episode_labels"] == [ep.label for ep in episodes]
    reference = block["policies"]["pratique_habituelle"]
    rule = block["policies"][BEST_RULE]
    for name, entry in block["policies"].items():
        for metric, stats in entry.items():
            values = np.asarray(stats["per_episode"])
            assert len(values) == len(episodes)
            assert stats["mean"] == pytest.approx(values.mean())
            delta = values - np.asarray(reference[metric]["per_episode"])
            assert stats["delta_vs_reference"] == pytest.approx(delta.mean())
            versus = values - np.asarray(rule[metric]["per_episode"])
            assert stats["delta_vs_baseline"] == pytest.approx(versus.mean())
        reward = np.asarray(entry["reward"]["per_episode"])
        assert pipeline.cluster_delta(block, name, BEST_RULE) == pytest.approx(
            float((reward - np.asarray(rule["reward"]["per_episode"])).mean())
        )
    assert pipeline.cluster_delta(block, "absente", BEST_RULE) is None


def test_misspecification_and_variant_entries_are_guarded_by_dataclass_fields(
    records: RecordSet,
) -> None:
    twin_fields = {f.name for f in fields(TwinConfig)}
    applied, skipped = applicable_overrides(MISSPECIFICATIONS, TwinConfig)
    assert {"orientation_peu_fiable", "offre_conservee"} <= set(applied) | set(skipped)
    for name, overrides in MISSPECIFICATIONS.items():
        applicable = set(overrides) <= twin_fields
        assert (name in applied) == applicable and (name in skipped) == (not applicable)
    sdpo_fields = {f.name for f in fields(SDPOConfig)}
    usable, missing = applicable_overrides(VARIANTS, SDPOConfig)
    assert set(usable) | set(missing) == set(VARIANTS)
    assert ("professeur_fige" in usable) == ("learn_hint_weights" in sdpo_fields)
    episode = _short(replay_episode(records, 3, 1), 24, 12)
    with pytest.raises(ValueError):
        sensitivity([episode], {"x": hosting_rule(1)}, TwinConfig(), {"faux": {"absent": 1}})


# -- site profiles --------------------------------------------------------------------------
def test_profile_a_export_is_unchanged(tmp_path: Path) -> None:
    """Pinned before profiles existed (same digest under the locked and a newer numpy)."""
    generate(tmp_path, weeks=9, seed=3)
    digest = hashlib.sha256((tmp_path / "sejours.csv").read_bytes()).hexdigest()
    assert digest == "30d75b2da2d039292db95ab365e53975015e5c39f20ec258eef24863dbb30e02"
    manifest = json.loads((tmp_path / "MANIFEST.json").read_text())
    assert manifest["profile"]["label"] == "A"


@pytest.mark.parametrize("profile", ["B", "C"])
def test_profiles_b_and_c_give_valid_exports_that_pass_the_fidelity_gate(
    profile: str, tmp_path: Path, raw_dir: Path
) -> None:
    raw, pseudo = tmp_path / "raw", tmp_path / "pseudo"
    summary = generate(raw, weeks=10, seed=0, profile=profile)
    assert summary["profile"] == profile
    assert json.loads((raw / "MANIFEST.json").read_text())["profile"]["label"] == profile
    export = load_export(raw / "sejours.csv", raw / "capacite.csv")
    assert set(export.rejected) <= {"chronologie_incoherente"}  # deliberate malformed rows
    reference = load_export(raw_dir / "sejours.csv", raw_dir / "capacite.csv")
    ratio = sum(export.capacity.values()) / sum(reference.capacity.values())
    assert ratio == pytest.approx(PROFILES[profile].bed_scale, abs=0.03)
    records = to_records(export)
    occupancy = observed_occupancy(records)[:, 168 * 2 : 168 * 9]
    rate = occupancy.sum() / (sum(records.capacity) * occupancy.shape[1])
    assert 0.8 <= rate <= 0.95
    result, _ = Pseudonymizer(KEY, f"site-{profile}", PseudonymizationPolicy()).apply(export)
    write_export(result, pseudo)
    require_pseudonymized(load_export(pseudo / "sejours.csv", pseudo / "capacite.csv"))
    config = PipelineConfig(test_weeks=3)
    gate = fidelity_gate(prepare(pseudo, config), config)
    assert gate["pass"], gate


# -- whole chain and campaign ----------------------------------------------------------------
def _results(value: Any) -> Any:
    """A report without what legitimately differs between two runs: digests of the
    pseudonymized inputs (they hold keyed tokens) and wall-clock timings."""
    if isinstance(value, dict):
        return {
            k: _results(v)
            for k, v in value.items()
            if k != "inputs_sha256" and "wall_time" not in k and k != "elapsed_s"
        }
    if isinstance(value, list):
        return [_results(v) for v in value]
    return value


def test_cluster_run_does_not_depend_on_the_throwaway_key(tmp_path: Path) -> None:
    config = PipelineConfig(test_weeks=2, variants=("grpo",), oracle_episodes=1)
    reports = [
        demo_chain(tmp_path / name, TINY_SDPO, config, weeks=8, seed=1, key=key, log=lambda _: None)
        for name, key in (("a", b"a" * 40), ("b", b"b" * 48))
    ]
    assert reports[0]["inputs_sha256"] != reports[1]["inputs_sha256"]
    assert _results(reports[0]) == _results(reports[1])


def test_campaign_command_runs_clusters_in_parallel_and_writes_strict_json(
    tmp_path: Path,
) -> None:
    work = tmp_path / "campagne"
    main(
        [
            "campaign",
            "--workdir", str(work),
            "--profiles", "A,B",
            "--seeds", "0",
            "--weeks", "8",
            "--test-weeks", "2",
            "--jobs", "2",
            "--iterations", "1",
            "--episodes", "1",
            "--horizon", "24",
            "--feedback-every", "12",
            "--oracle-episodes", "1",
            "--variants", "grpo",
            "--outlier-weights", "2,6",
        ]
    )  # fmt: skip

    def refuse(token: str) -> None:
        raise AssertionError(f"non-strict JSON constant {token}")

    summary = json.loads((work / "campaign.json").read_text(), parse_constant=refuse)
    assert [row["cluster"] for row in summary["clusters"]] == ["A_graine0", "B_graine0"]
    for row in summary["clusters"]:
        report = json.loads(
            (work / row["cluster"] / "chaine" / "resultats" / "report.json").read_text()
        )
        assert row["retained"] == report["fidelity"]["pass"]
        assert row["primary_delta"] == pytest.approx(
            pipeline.cluster_delta(report["held_out_real_weeks"], MAIN, BEST_RULE)
        )
    assert [e["cluster"] for e in summary["excluded"]] == [
        row["cluster"] for row in summary["clusters"] if not row["retained"]
    ]
    assert summary["primary"]["verdict"] in ("SUCCES", "ECHEC")
    deviations = " ".join(summary["deviations"])
    assert "`weeks` = 8" in deviations and "`iterations` = 1" in deviations
    text = (work / "campaign.md").read_text()
    assert "Critère principal" in text and "Écarts déclarés" in text
    assert "SEJ" not in text and "UF21" not in text
    with pytest.raises(SystemExit):
        main(["campaign", "--workdir", str(work)])  # refuses to overwrite
