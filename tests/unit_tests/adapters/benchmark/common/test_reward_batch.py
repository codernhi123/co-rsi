# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for auditable batch planning, mode isolation and Gate alignment."""

from copy import deepcopy

import pytest

from corsi.adapters.benchmark.judge.planning import unpack
from corsi.adapters.benchmark.judge.policy import admit_dataset
from corsi.adapters.benchmark.judge.reward_batch import freeze_batch, prepare_batch
from corsi.orchestration.reward import expand_reward
from tests.support.recipe import offline_recipe


def _match():
    check = dict(
        id="valid",
        method="csv_schema_conservation",
        evidence=["csv"],
        source="Check table",
        params={"required_columns": ["id"]},
        weight=1,
        required=True,
        feedback=True,
    )
    source = dict(id="csv", source="answer", name="answer", format="text", selector={}, public=True)
    plan = dict(task_id="a", requirements="Check table", checks=[check])
    return {"cards": {"table": "v1"}, "row": dict(plan=plan, evidence=[source], references={}, split="train")}


def test_batch_freezes_matches_and_collects_all_errors():
    task = {"task_id": "a", "split": "train"}
    match = _match()
    batch = prepare_batch([task], {"a": match})
    match["cards"]["table"] = "changed"
    bundle = freeze_batch(batch, expected_id=batch["batch_id"], reviewer="fixture")
    assert unpack(bundle)[0] == [match["row"]]
    batch["cards"]["a"]["table"] = "tampered"
    with pytest.raises(ValueError, match="changed"):
        freeze_batch(batch, expected_id=batch["batch_id"], reviewer="fixture")
    match["row"]["split"] = "val"
    with pytest.raises(ValueError) as error:
        prepare_batch([task, task, dict(task, task_id="b")], {"a": match, "extra": match})
    for reason in ("split mismatch", "duplicate ID", "b: Missing match", "unknown tasks"):
        assert reason in str(error.value)


def test_invalid_probe_contracts_are_rejected_before_execution():
    task = {"task_id": "a", "split": "train"}
    match = _match()
    check = match["row"]["plan"]["checks"][0]
    check["params"]["expected_column_sums"] = {"amount": [3, -1]}
    with pytest.raises(ValueError, match="tolerance"):
        prepare_batch([task], {"a": match})
    check.update(method="xlsx_workbook_probe", params={})
    with pytest.raises(ValueError, match="formats"):
        prepare_batch([task], {"a": match})
    check.update(method="contains", params={"text": "id"})
    match["row"]["evidence"][0]["public"] = False
    with pytest.raises(ValueError, match="public evidence"):
        prepare_batch([task], {"a": match})


def _validation(*scores):
    items = [dict(task_id="a", repetition=0, status="graded", scores=row) for row in scores]
    return dict(split="val", complete=True, conditions={"id": "fixture"}, items=items)


def test_gate_rejects_duplicate_keys_regardless_of_order():
    parent = _validation({"reward": 0})
    candidate = _validation({"reward": 0}, {"reward": 1})
    parent["items"].append(dict(parent["items"][0], repetition=1))
    candidate["items"][1]["repetition"] = 1
    assert admit_dataset(candidate, parent, mode="official", primary_metric="reward").accepted


@pytest.mark.parametrize("values", [(0, 1), (1, 0)])
def test_gate_rejects_duplicate_keys_for_order(values):
    parent = _validation({"reward": 0})
    candidate = _validation(*[{"reward": v} for v in values])
    with pytest.raises(ValueError, match="Duplicate"):
        admit_dataset(candidate, parent, mode="official", primary_metric="reward")


@pytest.mark.parametrize(
    ("mode", "scores"),
    [
        ("self", {}),
        ("self", {"reward": False}),
        ("self", {"reward": float("nan")}),
        ("official", {}),
        ("official", {"reward": False}),
        ("official", {"reward": float("nan")}),
        ("hybrid", {}),
        ("hybrid", {"reward": False}),
        ("hybrid", {"reward": float("nan")}),
    ],
)
def test_gate_rejects_missing_or_nonfinite_scores_in_all_modes(mode, scores):
    with pytest.raises(ValueError, match="decision metric"):
        admit_dataset(_validation({"reward": 1}), _validation(scores), mode=mode, primary_metric="reward")


@pytest.mark.parametrize("mode", ["official", "self", "hybrid"])
def test_preset_reward_mode_expansion(tmp_path, mode):
    from corsi.kernel.recipe import normalize_recipe

    source = offline_recipe()
    recipe = deepcopy(source)
    recipe["reward"] = dict(mode=mode, manifest="plan.json")
    normalized = normalize_recipe(recipe, base_dir=tmp_path, components=False)
    assert "reward" not in normalized.config
    assert "run_official_eval" not in normalized.config["target"]["adapter"].get("config", {})
    assert normalized.config["orchestrator"]["operators"]["gate"]["config"]["mode"] == mode
    if mode == "official":
        assert normalized.config["evaluation"]["benchmark"] == source["evaluation"]["benchmark"]
    if mode == "hybrid":
        assert normalized.config["evaluation"]["benchmark"]["config"]["preserve_native_input"]

    opt_in_recipe = deepcopy(source)
    opt_in_recipe["target"]["adapter"]["config"] = {"run_official_eval": True}
    opt_in_recipe["reward"] = dict(mode=mode, manifest="plan.json", mechanism_check_ids=["m_chk"])
    expand_reward(opt_in_recipe)
    assert opt_in_recipe["target"]["adapter"]["config"]["run_official_eval"] == (mode != "self")
    if mode == "hybrid":
        assert opt_in_recipe["evaluation"]["benchmark"]["config"]["mechanism_check_ids"] == ["m_chk"]


@pytest.mark.parametrize(
    "options",
    [{"mode": "self"}, {"mode": "invalid"}, {"mode": "hybrid", "unknown": True}],
)
def test_expand_reward_rejects_invalid_options(options):
    with pytest.raises(ValueError):
        expand_reward(dict(offline_recipe(), reward=options))


def test_preset_disables_official_scoring_only_for_self(tmp_path):
    from corsi.kernel.recipe import normalize_recipe

    source = offline_recipe()
    pm_recipe = deepcopy(source)
    pm_recipe["target"]["adapter"] = {"module": "corsi.adapters.target.personamem", "name": "PersonaMemTarget"}
    pm_recipe["evaluation"]["benchmark"] = {"use": "personamem", "config": {"dataset_path": "pm2.json"}}
    pm_recipe["reward"] = {"mode": "hybrid", "manifest": "plan.json"}
    checked_pm = normalize_recipe(pm_recipe, base_dir=tmp_path)
    assert checked_pm.config["evaluation"]["benchmark"]["config"]["native"]["name"] == "PersonaMemBenchmark"
    assert checked_pm.config["target"]["adapter"]["config"]["run_official_eval"] is True

    short_recipe = {
        "target": {"kind": "agent", "backend": "liteagent"},
        "orchestrator": {"operators": {}},
        "evaluation": {"benchmark": {"use": "personamem", "config": {"dataset_path": "pm2.json"}}},
        "reward": {"mode": "hybrid", "manifest": "plan.json"},
    }
    expand_reward(short_recipe)
    assert short_recipe["evaluation"]["benchmark"]["config"]["native"] == {
        "module": "corsi.adapters.benchmark.personamem.benchmark",
        "name": "PersonaMemBenchmark",
        "config": {"dataset_path": "pm2.json"},
    }


def _examples():
    return {
        "a": {
            "valid": {
                "positive": [{"csv": "id,amount\nA,10\nB,20"}],
                "equivalent": [{"csv": "amount,id\n20,B\n10,A"}],
                "negative": [{"csv": "other,amount\nA,10\nB,20"}],
            }
        }
    }


def _verified(cases):
    return prepare_batch([dict(task_id="a", split="train")], {"a": _match()}, cases=cases)


def test_validation_cases_are_frozen_without_sample_contents():
    batch = _verified(_examples())
    assert batch["validation"]["a"]["checks"]["valid"]["counts"] == {"correct": 3}
    assert "A,10" not in str(batch)
    manifest = freeze_batch(batch, expected_id=batch["batch_id"], reviewer="review", require_validation=True)
    assert ":verified:" in unpack(manifest)[1]["provenance"]
    batch.pop("validation")
    with pytest.raises(ValueError, match="changed"):
        freeze_batch(batch, expected_id=batch["batch_id"], reviewer="review")


@pytest.mark.parametrize(
    ("category", "sample", "outcome"),
    [
        ("negative", {"csv": "id,amount\nA,20\nB,10"}, "false_accept"),
        ("positive", {"csv": "other\nB"}, "false_reject"),
        ("equivalent", {}, "unknown"),
        ("negative", {"csv": {"base64": "/w=="}}, "error"),
    ],
)
def test_bad_labels_unknowns_and_missed_row_swap_block_freezing(category, sample, outcome):
    cases = _examples()
    cases["a"]["valid"][category] = [sample]
    batch = _verified(cases)
    outcome_counts = batch["validation"]["a"]["checks"]["valid"]["counts"]
    assert outcome_counts[outcome] == 1
    with pytest.raises(ValueError, match="validation failed"):
        freeze_batch(batch, expected_id=batch["batch_id"], reviewer="review")


def test_validation_suite_coverage():
    cases = _examples()
    suite = cases["a"]["valid"]
    suite["equivalent"] = suite["positive"]
    with pytest.raises(ValueError, match="Repeated"):
        _verified(cases)
    suite.pop("equivalent")
    with pytest.raises(ValueError, match="equivalent"):
        _verified(cases)
    batch = _verified(None)
    with pytest.raises(ValueError, match="cases required"):
        freeze_batch(batch, expected_id=batch["batch_id"], reviewer="review", require_validation=True)


@pytest.mark.parametrize("kind", ["crash", "invalid"])
def test_probe_handles_crash_and_invalid_verdicts(kind):
    import time
    from dataclasses import replace

    from corsi.adapters.benchmark.judge.probe_registry import PROBES

    probe = PROBES["csv_schema_conservation"]
    item = _match()["row"]["plan"]["checks"][0]

    def crash(*args):
        raise OSError("private failure detail")

    def invalid(*args):
        return dict(criterion_id="other", status="pass", score=1)

    func = crash if kind == "crash" else invalid
    report = replace(probe, run=func).execute(item, {}, [], deadline=time.monotonic() + 30)
    assert report["status"] == "error" and report["score"] is None
    assert "private" not in report["reason"]


def test_probe_invalid_late_and_failed_verdicts(monkeypatch):
    import time

    from corsi.adapters.benchmark.judge.probe_registry import PROBES

    probe = PROBES["csv_schema_conservation"]
    item = _match()["row"]["plan"]["checks"][0]
    clock = iter([0.0, 2.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    result = probe.execute(item, item["params"], ["id\nA"], deadline=1.0)
    assert result["status"] == "error" and "budget" in result["reason"]


def test_missing_result_on_both_sides_cannot_win():
    from corsi.adapters.benchmark.judge.planning import index_tasks

    with pytest.raises(ValueError, match="duplicate"):
        index_tasks([{"task_id": "a"}, {"task_id": "a"}])
    parent = _validation({"reward": 0}, {"reward": 0})
    parent["items"][1].update(repetition=1, status="error", scores={})
    candidate = deepcopy(parent)
    candidate["items"][0]["scores"]["reward"] = 1
    decision = admit_dataset(candidate, parent, mode="official", primary_metric="reward")
    assert not decision.accepted
    candidate["items"][1]["status"] = "bad"
    with pytest.raises(ValueError, match="status"):
        admit_dataset(candidate, parent, mode="official", primary_metric="reward")


def test_matching_but_incomplete_reports_cannot_hide_missing_repetitions():
    parent = _validation({"reward": 0})
    parent["conditions"] = {"tasks": [["a", "content-a"]], "repetitions": 2}
    child = deepcopy(parent)
    child["items"][0]["scores"]["reward"] = 1
    with pytest.raises(ValueError, match="coverage mismatch"):
        admit_dataset(child, parent, mode="official", primary_metric="reward")
    for report in (child, parent):
        report["items"].append(dict(report["items"][0], repetition=1))
    assert admit_dataset(child, parent, mode="official", primary_metric="reward").accepted
    child["items"][1]["content_id"] = "unrelated"
    with pytest.raises(ValueError, match="mismatched"):
        admit_dataset(child, parent, mode="official", primary_metric="reward")


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("official", "correct"), ("hybrid", "native.correct"), ("self", "quality_lower_bound")],
)
def test_reward_preset_accepts_native_success_metric(mode, expected):
    judge_model = {"name": "gpt-4.1", "base_url_env": "JUDGE_BASE", "api_key_env": "JUDGE_KEY"}
    recipe = offline_recipe()
    recipe["reward"] = dict(
        mode=mode,
        native_metric="correct",
        manifest="plan.json",
        model=judge_model,
        mechanism_check_ids=["mech_formula"],
        lessons_log_path="lessons.jsonl",
    )
    expand_reward(recipe)
    assert recipe["evaluation"]["primary_metric"] == expected
    if mode == "self":
        assert recipe["evaluation"]["benchmark"]["config"]["model"] == judge_model
        assert recipe["orchestrator"]["operators"]["diagnose"]["config"]["mechanism_check_ids"] == ["mech_formula"]
    if mode == "hybrid":
        assert recipe["evaluation"]["benchmark"]["config"]["native_requirements"] == {"correct": 1.0}
        assert recipe["evaluation"]["benchmark"]["config"]["checks"]["model"] == judge_model
        assert recipe["orchestrator"]["operators"]["diagnose"]["config"]["mechanism_check_ids"] == ["mech_formula"]
        assert recipe["orchestrator"]["operators"]["diagnose"]["config"]["lessons_log_path"] == "lessons.jsonl"


@pytest.mark.parametrize("invalid", [True, None, " ", " correct"])
def test_reward_preset_rejects_invalid_native_metric(invalid):
    recipe = offline_recipe()
    recipe["reward"] = dict(mode="official", native_metric=invalid)
    with pytest.raises(ValueError, match="native_metric"):
        expand_reward(recipe)


def test_prepare_and_freeze_batch_allows_disabling_paradigm_priors():
    task = {"task_id": "a", "split": "train"}
    no_prior_match = {"row": _match()["row"]}
    with pytest.raises(ValueError, match="Expected matched card versions"):
        prepare_batch([task], {"a": no_prior_match})
    with pytest.raises(ValueError, match="boolean"):
        prepare_batch([task], {"a": no_prior_match}, use_paradigm_priors="no")
    with pytest.raises(ValueError, match="Unexpected card versions"):
        prepare_batch([task], {"a": _match()}, use_paradigm_priors=False)

    batch = prepare_batch([task], {"a": no_prior_match}, use_paradigm_priors=False)
    assert batch["use_paradigm_priors"] is False
    assert batch["cards"] == {"a": {}}
    assert batch["draft"]["provenance"].startswith("no_prior:")
    tampered = dict(batch, cards={"a": {"cli_skill_pipeline": "1"}})
    with pytest.raises(ValueError, match="Unexpected card versions"):
        freeze_batch(tampered, expected_id=batch["batch_id"], reviewer="fixture")
    frozen = freeze_batch(batch, expected_id=batch["batch_id"], reviewer="fixture")
    rows, meta = unpack(frozen)
    assert rows == [no_prior_match["row"]]
    assert meta["provenance"].startswith("no_prior:")
