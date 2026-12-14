"""Fixes of the hostile review, round 1, of bench v2: post-cutoff destinations, independent
random streams, read-back training protocol, frozen deviation checks, tie reporting, the
delayed-lever timing diagnostic, beta monotonicity and the bench v1 fidelity reference."""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hospitalos.twin import pipeline
from hospitalos.twin.augment import (
    Episode,
    InitialPatient,
    bootstrap_episode,
    destination_drawer,
    snapshot,
)
from hospitalos.twin.calibrate import (
    RecordSet,
    as_of,
    calibrate,
    destination_probability,
    to_records,
)
from hospitalos.twin.contract import DESTINATIONS, load_export
from hospitalos.twin.env import ACTION_TYPES, DigitalTwin, Policy, TwinConfig, usual_practice
from hospitalos.twin.evaluate import request_timing
from hospitalos.twin.pipeline import (
    BEST_RULE,
    FROZEN_PIPELINE,
    FROZEN_SDPO,
    FROZEN_TWIN,
    MAIN,
    CampaignConfig,
    PipelineConfig,
    RuleFamily,
    campaign_deviations,
    cluster_seed,
    derive_seed,
    fidelity_gate,
    hint_weight_steps,
    parameter_grid,
    pool_campaign,
    prepare,
    render_campaign,
    training_protocol,
    tune_rules,
)
from hospitalos.twin.policy import PolicyFactory, SoftmaxPolicy
from hospitalos.twin.sdpo import HINTS, SDPOConfig, TrainingResult

DOMICILE, SMR = DESTINATIONS.index("domicile"), DESTINATIONS.index("smr")


# -- minor 4: a destination is only known at the exit ---------------------------------------
def _as_of_with_marked_destinations(pseudo_dir: Path, weeks: int) -> RecordSet:
    """Training records as of the end of `weeks`, where every completed stay goes home and
    every stay still in progress at the cutoff is recorded as going to a SMR."""
    export = load_export(pseudo_dir / "sejours.csv", pseudo_dir / "capacite.csv")
    full = to_records(export)
    train = to_records(as_of(export, full.origin + dt.timedelta(hours=168 * weeks)))
    marked = tuple(replace(r, destination=SMR if r.censored else DOMICILE) for r in train.records)
    return replace(train, records=marked)


def test_censored_destinations_never_reach_the_calibration_or_the_episodes(
    pseudo_dir: Path,
) -> None:
    train = _as_of_with_marked_destinations(pseudo_dir, weeks=6)
    hour = 168 * (train.weeks - 1)
    present = [r for r in train.records if r.censored and r.observed_admission_h < hour]
    assert present, "the cutoff must leave stays in progress in the last snapshot"
    shares, _ = destination_probability(train)
    assert np.allclose(shares[:, DOMICILE], 1.0) and np.allclose(shares[:, SMR], 0.0)
    assert np.allclose(calibrate(train).destination_probability[:, SMR], 0.0)
    initial = snapshot(train, hour, np.random.default_rng(0))
    assert len(initial) >= len(present)
    assert {p.destination for p in initial} == {DOMICILE}  # SMR would be post-cutoff
    for seed in range(5):
        episode = bootstrap_episode(train, np.random.default_rng(seed), weeks=2)
        destinations = {a.destination for hour_ in episode.arrivals for a in hour_}
        assert SMR not in destinations
        assert {p.destination for p in episode.initial} <= {DOMICILE}


def test_destination_drawer_keeps_completed_stays_and_draws_censored_ones(
    records: RecordSet,
) -> None:
    draw = destination_drawer(records, np.random.default_rng(3))
    complete = [r for r in records.records if not r.censored]
    assert all(draw(r) == r.destination for r in complete[:200])
    censored = replace(complete[0], censored=True)
    shares, _ = destination_probability(records)
    support = set(np.flatnonzero(shares[censored.unit] > 0).tolist())
    draws = {draw(censored) for _ in range(200)}
    assert draws <= support and len(draws) > 1


# -- minor 3: independent streams -----------------------------------------------------------
def test_derived_seeds_separate_purposes_weeks_profiles_and_seeds() -> None:
    keys = [
        (purpose, seed, week)
        for purpose in (pipeline.STREAM_REPLAY, pipeline.STREAM_STRESS)
        for seed in range(3)
        for week in range(16, 28)
    ]
    seeds = [derive_seed(*k) for k in keys]
    assert len(set(seeds)) == len(seeds)
    assert all(0 <= s < 2**63 for s in seeds)
    assert derive_seed(pipeline.STREAM_REPLAY, 0, 19) != derive_seed(pipeline.STREAM_REPLAY, 1, 18)
    assert derive_seed(1, 2, 3) == derive_seed(1, 2, 3)
    clusters = {cluster_seed(p, s) for p in ("A", "B", "C") for s in (0, 1, 2)}
    assert len(clusters) == 9
    # usable everywhere a seed is: generators and the effect-prior spawn key
    np.random.default_rng(cluster_seed("C", 2)).random()
    np.random.SeedSequence(cluster_seed("C", 2), spawn_key=(1,)).generate_state(1)


def test_campaign_clusters_get_distinct_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[str, int, int, int]] = []

    def fake_job(job: pipeline.ClusterJob) -> dict[str, Any]:
        _work, profile, seed, _weeks, sdpo, config = job
        seen.append((profile, seed, sdpo.seed, config.seed))
        if len(seen) == 2:
            raise RuntimeError("stop after recording the jobs")
        return {"cluster": pipeline.cluster_name(profile, seed), "elapsed_s": 0.0}

    monkeypatch.setattr(pipeline, "_cluster_job", fake_job)
    with pytest.raises(RuntimeError):
        pipeline.run_campaign(
            tmp_path / "campagne",
            CampaignConfig(profiles=("A", "B"), seeds=(0,), jobs=1),
            SDPOConfig(),
            PipelineConfig(),
            log=lambda _msg: None,
        )
    assert seen == [
        ("A", 0, cluster_seed("A", 0), cluster_seed("A", 0)),
        ("B", 0, cluster_seed("B", 0), cluster_seed("B", 0)),
    ]
    assert cluster_seed("A", 0) != cluster_seed("B", 0)


# -- minor 5: what was trained, against a frozen plan ----------------------------------------
def _result(**config: Any) -> TrainingResult:
    return TrainingResult(policy=SoftmaxPolicy(), hint_weights=np.zeros((4, 2)), config=config)


def test_training_protocol_is_read_back_from_the_results() -> None:
    good = {"a": _result(continuation="supplied", effect_prior=True)}
    assert training_protocol(good)["continuation"] == BEST_RULE
    assert training_protocol(good)["effect_prior"] is True
    mixed = {**good, "b": _result(continuation="usual", effect_prior=False)}
    protocol = training_protocol(mixed)
    assert protocol["continuation"] == "mixte" and protocol["effect_prior"] is False
    assert protocol["variants"]["b"] == {"continuation": "usual", "effect_prior": False}


def _plan() -> tuple[CampaignConfig, SDPOConfig, PipelineConfig]:
    preregistered = PipelineConfig(test_weeks=11, outlier_weight_grid=(2.0, 6.0, 12.0))
    return CampaignConfig(), SDPOConfig(), preregistered


def _recorded(
    sdpo: SDPOConfig, config: PipelineConfig, twin: TwinConfig, variants: dict[str, Any]
) -> dict[str, Any]:
    return {
        "sdpo_config": asdict(sdpo),
        "pipeline_config": asdict(config),
        "twin_config": asdict(replace(twin, outlier_after_h=3, hosting_delay_quantiles=(1.0,))),
        "variants": variants,
        "training_protocol": {"continuation": BEST_RULE, "effect_prior": True},
        "rules": {"unregistered_preregistered_families": []},
    }


def test_the_preregistered_plan_has_no_deviation_and_any_override_is_declared() -> None:
    campaign, sdpo, config = _plan()
    variants = {name: dict(pipeline.VARIANTS[name]) for name in pipeline.PREREGISTERED_VARIANTS}
    clean = _recorded(sdpo, config, TwinConfig(), {MAIN: {}, **variants})
    assert campaign_deviations(campaign, sdpo, config, [clean], []) == []
    assert set(FROZEN_SDPO) <= set(asdict(sdpo)) and set(FROZEN_PIPELINE) <= set(asdict(config))
    assert set(FROZEN_TWIN) <= set(asdict(TwinConfig()))
    # overrides the old checks could not see
    jsd = replace(sdpo, divergence="jsd")
    share = replace(config, parametric_share=0.5, oracle_episodes=0)
    altered = _recorded(
        jsd, share, replace(TwinConfig(), w_request=1.0), {**variants, "grpo": {"rl_weight": 0.9}}
    )
    text = " ".join(campaign_deviations(campaign, jsd, share, [altered], []))
    for needle in ("`divergence`", "`parametric_share`", "`oracle_episodes`", "`w_request`"):
        assert needle in text
    assert "`grpo`" in text
    assert text.count("`divergence`") == 1  # declared once, not once per source
    # a run that recorded something else than what was passed
    drift = _recorded(replace(sdpo, epochs=3), config, TwinConfig(), variants)
    assert any("`epochs`" in d for d in campaign_deviations(campaign, sdpo, config, [drift], []))
    unprotected = {**clean, "training_protocol": {"continuation": "usual", "effect_prior": False}}
    text = " ".join(campaign_deviations(campaign, sdpo, config, [unprotected], []))
    assert "Continuation" in text and "a priori" in text


# -- minor 2: ties of the tuning --------------------------------------------------------------
def _usual(_: Any) -> PolicyFactory:
    return lambda twin: usual_practice


def test_ties_of_the_tuning_are_reported(records: RecordSet) -> None:
    factory = pipeline.episode_factory(records.window(0, 168 * 6), 0.3, last_week=5)
    episodes = pipeline.make_tuning_episodes(factory, 2, seed=5)
    families = (
        RuleFamily("premiere", _usual, parameter_grid(x=(1, 2, 3))),
        RuleFamily("seconde", _usual, parameter_grid(x=(1, 2))),
    )
    tuned = tune_rules(families, episodes, TwinConfig())
    assert (tuned.best_family, tuned.best_params) == ("premiere", {"x": 3})
    assert tuned.families["premiere"]["tied_best_points"] == 3
    tied = tuned.summary()["best"]["tied_with"]
    assert len(tied) == 4 and {"family": "premiere", "params": {"x": 3}} not in tied


# -- M1: what a horizon sees of the delayed lever --------------------------------------------
def _one_patient(clinical_left: int, hours: int) -> Episode:
    patient = InitialPatient(
        pid=1,
        unit_req=0,
        host=0,
        clinical_left=clinical_left,
        aval_left=30,
        waited=0,
        admitted_h=-5,
        cleared_h=None,
        u_effect=0.5,
        destination=SMR,
        u_signal=0.1,  # oriented "aval", correctly
        u_host=0.5,
    )
    return Episode(
        arrivals=tuple(() for _ in range(hours)),
        capacity=np.full((1, hours), 10, dtype=np.int64),
        warmup_h=0,
        label="test",
        initial=(patient,),
        clinical_median_h=(50.0,),
    )


def _request_at_zero(twin: DigitalTwin) -> Policy:
    request = twin.encode("demander_aval", 0)
    return lambda state: request if state.t == 0 and twin.mask(state)[request] else 0


def test_request_timing_matches_a_hand_computation() -> None:
    # request at 0, decision at 9, D = 30: new exit 30 instead of 39, 9 bed-hours freed
    config = TwinConfig()
    whole = request_timing([_one_patient(10, 96)], _request_at_zero, config, horizon_h=72)
    assert whole["requests"] == whole["effective_requests"] == 1
    assert whole["freed_bed_h"] == 9
    assert whole["share_freed_within_episode"] == whole["share_freed_within_horizon"] == 1.0
    assert whole["median_request_to_new_exit_h"] == 30
    assert whole["share_new_exit_beyond_horizon"] == 0.0
    short = request_timing([_one_patient(10, 35)], _request_at_zero, config, horizon_h=33)
    assert short["share_freed_within_episode"] == pytest.approx(5 / 9)  # [30, 39) cut at 35
    assert short["share_freed_within_horizon"] == pytest.approx(3 / 9)  # cut at 0 + 33
    assert short["share_new_exit_beyond_horizon"] == 0.0
    blind = request_timing([_one_patient(10, 96)], _request_at_zero, config, horizon_h=29)
    assert blind["share_freed_within_horizon"] == 0.0  # the whole effect is past the horizon
    assert blind["share_new_exit_beyond_horizon"] == 1.0
    pending = request_timing([_one_patient(200, 96)], _request_at_zero, config, horizon_h=72)
    assert pending["pending_true_need_at_end"] == 1 and pending["effective_requests"] == 0
    assert pending["share_freed_within_horizon"] is None


# -- M2: beta rises by construction -----------------------------------------------------------
def test_hint_weight_steps_count_the_sign_of_every_change() -> None:
    def history(step: float, down: str | None = None) -> list[dict[str, float]]:
        out = []
        for i in range(1, 3):
            entry = {
                f"hint_weight_{kind}_{hint}": prior + i * step
                for kind in ACTION_TYPES
                for hint, prior in zip(HINTS, (2.0, 1.0), strict=True)
            }
            if down:
                entry[down] = 0.0
            out.append(entry)
        return out

    report = {
        "sdpo_config": {"hint_prior": [2.0, 1.0]},
        "training": {
            MAIN: {"history": history(0.25)},
            "sdpo_pur": {"history": history(0.1, f"hint_weight_{ACTION_TYPES[0]}_{HINTS[1]}")},
            "grpo": {"history": history(-1.0)},  # not distilled: not counted
        },
    }
    steps = hint_weight_steps([report])
    per_variant = 2 * len(ACTION_TYPES) * len(HINTS)
    assert steps["total"] == 2 * per_variant
    assert steps["non_negative"] == 2 * per_variant - 1  # 1.0 -> 0.0; then 0.0 -> 0.0 is flat


# -- minor 1: bench v1 fidelity reference ----------------------------------------------------
def test_fidelity_gate_reports_the_bench_v1_usual_practice(pseudo_dir: Path) -> None:
    config = PipelineConfig(test_weeks=2)
    prepared = prepare(pseudo_dir, config)
    assert prepared.twin_config.hosting_delay_quantiles  # v2: per-patient delays
    gate = fidelity_gate(prepared, config)
    v1 = replace(prepared, twin_config=replace(prepared.twin_config, hosting_delay_quantiles=()))
    reference = fidelity_gate(v1, config)
    assert gate["v1_median_rule"]["relative_census_mae"] == reference["relative_census_mae"]
    assert (
        gate["v1_median_rule"]["queue_ratio_twin_over_observed"]
        == reference["queue_ratio_twin_over_observed"]
    )


def test_campaign_report_shows_the_review_diagnostics() -> None:
    def block(delta: float) -> dict[str, Any]:
        return {
            "episodes": 2,
            "policies": {
                BEST_RULE: {"reward": {"per_episode": [100.0, 100.0]}},
                MAIN: {"reward": {"per_episode": [100.0 + delta, 100.0 + delta]}},
            },
        }

    timing = {
        "horizon_h": 72,
        "requests": 40,
        "effective_requests": 10,
        "pending_true_need_at_end": 3,
        "freed_bed_h": 200.0,
        "share_freed_within_episode": 0.5,
        "share_freed_within_horizon": 0.1,
        "share_new_exit_beyond_horizon": 0.6,
        "median_request_to_new_exit_h": 80.0,
    }
    clusters = []
    for i, ratio in enumerate((0.9, 0.95)):
        report = {
            "fidelity": {
                "pass": True,
                "relative_census_mae": 0.02,
                "queue_ratio_twin_over_observed": ratio,
                "v1_median_rule": {
                    "relative_census_mae": 0.01,
                    "queue_ratio_twin_over_observed": 0.92,
                },
            },
            "rules": {
                "best": {
                    "family": "regle_combinee",
                    "params": {"threshold_h": 1, "fraction": 1.0},
                    "tied_with": [{"family": "regle_combinee", "params": {"fraction": 0.75}}],
                },
                "unregistered_preregistered_families": [],
            },
            "held_out_real_weeks": block(-1.0 - i),
            "misspecification": {},
            "skipped_misspecifications": {},
            "skipped_variants": {},
            "causal_alignment": {},
            "training_protocol": {"continuation": BEST_RULE, "effect_prior": True},
            "oracle_subset": None,
            "outlier_weight_sensitivity": None,
            "request_timing": {BEST_RULE: timing},
        }
        clusters.append({"cluster": f"A_graine{i}", "profile": "A", "seed": i, "report": report})
    summary = pool_campaign(clusters, CampaignConfig(), SDPOConfig(), PipelineConfig())
    item3 = summary["descriptive"]["fidelity_item3"]
    assert item3["queue_ratio_v2_closer_to_one"] == 1 and item3["census_mae_v2_lower"] == 0
    assert summary["clusters"][0]["best_rule_ties"] == 1
    pooled = summary["descriptive"]["request_timing"][BEST_RULE]
    assert pooled["share_freed_within_horizon"] == pytest.approx(0.1)
    assert pooled["clusters_with_effective_requests"] == 2
    text = render_campaign(summary)
    for needle in (
        "clairvoyant",
        "Ex aequo",
        "Item 3 du banc v2",
        "non confirmée",
        "Levier différé",
        "β croissant",
    ):
        assert needle in text


# -- re-pooling a finished campaign without retraining ---------------------------------------
def test_repool_recomputes_a_finished_campaign(tmp_path: Path) -> None:
    import json

    from hospitalos.twin.__main__ import main
    from hospitalos.twin.pipeline import repool_campaign

    from .test_protocol_v2 import _cluster

    clusters = [
        _cluster("A_graine0", {MAIN: [4.0, 6.0], "grpo": [1.0, 2.0]}),
        _cluster("A_graine1", {MAIN: [6.0, 9.0], "grpo": [2.0, 2.0]}),
        _cluster("A_graine2", {MAIN: [-1.0, 3.0], "grpo": [0.0, 5.0]}),
    ]
    campaign = CampaignConfig(profiles=("A",), seeds=(0, 1, 2))
    summary = pool_campaign(clusters, campaign, SDPOConfig(), PipelineConfig())
    for cluster in clusters:
        path = tmp_path / cluster["cluster"] / "chaine" / "resultats" / "report.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(cluster["report"]))
    (tmp_path / "campaign.json").write_text(json.dumps(summary))
    again = repool_campaign(tmp_path, log=lambda _msg: None)
    assert again == json.loads(json.dumps(summary))
    main(["repool", "--workdir", str(tmp_path)])
    assert json.loads((tmp_path / "campaign.json").read_text()) == again
    assert "Verdict" in (tmp_path / "campaign.md").read_text()


def test_pooled_request_timing_weights_shares_by_freed_bed_hours() -> None:
    from hospitalos.twin.pipeline import pool_request_timing

    def entry(effective: int, freed: float, share: float) -> dict[str, Any]:
        return {
            "horizon_h": 72,
            "requests": 2 * effective,
            "effective_requests": effective,
            "pending_true_need_at_end": 1,
            "freed_bed_h": freed,
            "share_freed_within_episode": share,
            "share_freed_within_horizon": share / 2,
            "share_new_exit_beyond_horizon": share,
            "median_request_to_new_exit_h": 10.0 * effective,
        }

    idle = {**entry(0, 0.0, 0.0), "share_freed_within_episode": None}
    pooled = pool_request_timing([entry(1, 100.0, 0.2), entry(3, 300.0, 0.6), idle])
    assert pooled["clusters"] == 3 and pooled["clusters_with_effective_requests"] == 2
    assert pooled["share_freed_within_episode"] == pytest.approx((20 + 180) / 400)
    assert pooled["share_new_exit_beyond_horizon"] == pytest.approx((0.2 + 1.8) / 4)
    assert pooled["requests"] == pytest.approx(8 / 3)  # zeros included
    assert pool_request_timing([idle])["share_freed_within_horizon"] is None
