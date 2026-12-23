# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for HyperAgents (DGM-H) metacognitive self-modification, staged eval, baselines and resume."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.system_tests.algorithm.hyperagents.components import (
    ComplementaryTarget,
    HookParentModel,
    TwoValStagedBenchmark,
    hook_recipe,
    recipe,
    self_referential_recipe,
)

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def _model_requests(tmp_path):
    return [json.loads(line) for line in (tmp_path / "model.jsonl").read_text().splitlines()]


def test_hyperagents_metacognitive_coevolution_staged_eval_and_val_selection(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen1 = run._kernel.journal.get("hyperagents:gen:1:state")
        assert len(gen1["archive"]) == 3  # root + V1 + V2
        v2_snapshot = gen1["archive"][2]["snapshot_id"]
        assert result["selected_version"] == v2_snapshot

    requests = _model_requests(tmp_path)
    diagnose_requests = [
        req for req in requests if "Active Meta Agent Strategy (Self-Referential)" in req[0]["content"]
    ]
    assert len(diagnose_requests) == 2
    # Gen 0 uses initial meta strategy; Gen 1 dynamically loads evolved meta strategy from V1!
    assert "INITIAL_META_STRATEGY" in diagnose_requests[0][0]["content"]
    assert "EVOLVED_META_STRATEGY_V1" in diagnose_requests[1][0]["content"]
    # Test split is never leaked into model requests
    assert '"split": "test"' not in json.dumps(requests)

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    # Root (0.2 <= 0.4) only runs staged; V1 (0.6 > 0.4) and V2 (1.0 > 0.4) run staged + full
    assert "hyperagents:init:train:staged" in eval_ids
    assert "hyperagents:init:train:full" not in eval_ids
    assert "attempt-0:train:staged" in eval_ids
    assert "attempt-0:train:full" in eval_ids
    assert "attempt-1:train:staged" in eval_ids
    assert "attempt-1:train:full" in eval_ids


def test_hyperagents_no_selfimprove_rejects_meta_modifications(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_generation=1, run_baseline="no_selfimprove")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen0 = run._kernel.journal.get("hyperagents:gen:0:state")
        # Offline model tries to modify prompts/meta_agent.md -> rejected under no_selfimprove
        assert len(gen0["archive"]) == 1
        assert result["selected_version"] == gen0["archive"][0]["snapshot_id"]

    report = read_report(directory)
    terminal = report["attempts"][0]["terminal"]["event"]
    assert terminal["status"] == "rejected_filter"
    assert "no_selfimprove" in terminal["reason"]


def test_hyperagents_no_archive_only_exposes_parent_and_uses_latest(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_generation=2, run_baseline="no_archive")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        run.run()

    requests = _model_requests(tmp_path)
    diagnose_requests = [
        req for req in requests if "Active Meta Agent Strategy (Self-Referential)" in req[0]["content"]
    ]
    assert "parent_only (no_archive baseline)" in diagnose_requests[1][1]["content"]
    # Only 1 entry (the parent) appears in archive summary for gen 1
    assert diagnose_requests[1][1]["content"].count('"snapshot_id":') == 1


def test_hyperagents_resume_reuses_completed_generation_and_calls(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, max_generation=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "hyperagents:generation-committed":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    calls_before_resume = len(_model_requests(tmp_path))
    assert calls_before_resume == 2  # gen0 diagnose + gen0 optimize

    with resume_run(directory) as run:
        result = run.run()
        gen1 = run._kernel.journal.get("hyperagents:gen:1:state")
        assert result["selected_version"] == gen1["archive"][2]["snapshot_id"]

    # Only gen1 diagnose + gen1 optimize are newly invoked; gen0 calls are never repeated
    assert len(_model_requests(tmp_path)) == 4


def test_hyperagents_self_referential_worker_and_invalid_parent_marking(recipe_config, tmp_path):
    config = self_referential_recipe(recipe_config, tmp_path, max_generation=2, parent_selection="best")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen0 = run._kernel.journal.get("hyperagents:gen:0:state")
        gen1 = run._kernel.journal.get("hyperagents:gen:1:state")
        root_id = gen0["archive"][0]["snapshot_id"]
        v1_id = gen0["archive"][1]["snapshot_id"]
        # Gen 1 picks v1 (0.6 > 0.2), whose broken meta_agent.py marks v1 invalid without crashing
        v1_in_gen1 = next(node for node in gen1["archive"] if node["snapshot_id"] == v1_id)
        assert v1_in_gen1["valid_parent"] is False
        assert result["selected_version"] == root_id

        facts = UsageRecorder(run._kernel.archive).facts()
        worker_facts = [
            f for f in facts if f.get("context", {}).get("worker_snapshot_id") is not None
        ]
        assert {f["context"]["worker_snapshot_id"] for f in worker_facts} == {root_id, v1_id}


def test_hyperagents_edit_select_parent_sandbox_hook_resume_and_fallback(recipe_config, tmp_path, monkeypatch):
    # Real Python script run inside isolated subprocess sandbox selecting root (oldest) over V1
    select_script = (
        "def select_next_parent(payload):\n"
        "    assert 'archive' in payload and 'seed' in payload\n"
        "    return {'parent_id': payload['archive'][0]['snapshot_id']}\n"
    )
    config = hook_recipe(
        recipe_config,
        tmp_path,
        select_script=select_script,
        max_generation=2,
        edit_select_parent=True,
        parent_selection="best",
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "hyperagents:generation-committed":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    with resume_run(directory) as run:
        run.run()
        plan0 = run._kernel.journal.get("hyperagents:gen:0:plan")
        plan1 = run._kernel.journal.get("hyperagents:gen:1:plan")
        root_id = run._kernel.journal.get("run")["root_id"]
        assert plan0["selection_fallback"] is False
        assert plan1["selection_fallback"] is False
        # Even though V1 scored 0.6 > root 0.2, evolved select_next_parent.py picked root!
        assert plan1["parent_id"] == root_id
        assert run._kernel.journal.get("hook:hyperagents:gen:1:select_parent:result") is not None

    # Broken select_next_parent.py triggers clean fallback to built-in choose_parent
    bad_dir = tmp_path / "run-bad"
    bad_cfg = hook_recipe(
        recipe_config,
        tmp_path / "bad",
        select_script="def select_next_parent(payload):\n    raise RuntimeError('boom')\n",
        max_generation=1,
        edit_select_parent=True,
        parent_selection="best",
    )
    with create_run(normalize_recipe(bad_cfg, base_dir=tmp_path / "bad"), run_dir=bad_dir) as run:
        res_bad = run.run()
        plan0 = run._kernel.journal.get("hyperagents:gen:0:plan")
        assert plan0["selection_fallback"] is True
        assert res_bad["selected_version"] != run._kernel.journal.get("run")["root_id"]


def test_hyperagents_ensemble_second_order_evaluation_beats_members(recipe_config, tmp_path):
    config = hook_recipe(
        recipe_config,
        tmp_path,
        allow_ensemble=True,
        max_generation=3,
        optimize_option="ensemble",
        parent_selection="latest",
        staged_eval_samples=2,
        staged_eval_threshold=1.1,
    )
    config["target"]["adapter"] = dict(module=ComplementaryTarget.__module__, name=ComplementaryTarget.__name__)
    config["evaluation"]["benchmark"].update(
        module=TwoValStagedBenchmark.__module__, name=TwoValStagedBenchmark.__name__
    )
    config["worker"]["client"] = dict(module=HookParentModel.__module__, name=HookParentModel.__name__)

    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen2 = run._kernel.journal.get("hyperagents:gen:2:state")
        # Gen 0 -> MEMBER_A (0.5), Gen 1 -> MEMBER_B (0.5), Gen 2 -> ensemble (1.0, 0 Target calls!)
        assert len(gen2["archive"]) == 4
        ens_node = gen2["archive"][3]
        assert ens_node["is_ensemble"] is True
        assert ens_node["score"] == pytest.approx(1.0)
        assert ens_node["val_score"] == pytest.approx(1.0)
        assert ens_node["val_eval_id"] == "attempt-2:val:ensemble"
        assert result["selected_version"] == ens_node["snapshot_id"]
        assert result["selected_evaluation"]["evaluation_id"] == "attempt-2:val:ensemble"

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert "attempt-2:train:ensemble" in eval_ids
    assert "attempt-2:val:ensemble" in eval_ids
    # ComplementaryTarget raises AssertionError if Target.execute is ever called on AGGREGATOR_ONLY!
    target_calls = [json.loads(line) for line in (directory / "target-calls.jsonl").read_text().splitlines()]
    assert all(call["snapshot"] != ens_node["snapshot_id"] for call in target_calls)
