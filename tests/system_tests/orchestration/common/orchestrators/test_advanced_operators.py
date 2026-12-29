# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.support.advanced_pipeline import Target, advanced_config

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


@pytest.mark.usefixtures("direct_evaluation")
def test_probe_rejection_skips_candidate_val(recipe_config, tmp_path):
    config = advanced_config(recipe_config)
    config["orchestrator"]["operators"]["filter"]["config"]["min_gain"] = 2
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert run._kernel.journal.get("call:attempt-0:gate:identity") is None
        assert not run._kernel.archive.evaluation("attempt-0:candidate-val")
    assert result["attempts"][0]["terminal"]["event"]["status"] == "rejected_filter"
    assert "Train minibatch gain=" in result["attempts"][0]["terminal"]["event"]["reason"]
    calls = [json.loads(line) for line in (tmp_path / "run/target-calls.jsonl").read_text().splitlines()]
    assert len(calls) == 3
    assert sum(call["task"] == "val" for call in calls) == 1


@pytest.mark.usefixtures("direct_evaluation")
def test_repeated_rejected_candidate_is_deduplicated_without_new_evaluations(recipe_config, tmp_path):
    config = advanced_config(recipe_config)
    config["loop"]["max_attempts"] = 2
    config["orchestrator"]["operators"]["gate"]["config"]["max_cost"] = 0
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        first, second = (item["terminal"]["event"] for item in result["attempts"])
        assert first["status"] == "rejected_gate"
        assert second["status"] == "rejected_filter"
        assert "Repeated change" in second["reason"]
        candidate = first["candidate"]["snapshot_id"]
        assert second["parent"]["snapshot_id"] == run.root_id
        assert second["candidate"]["snapshot_id"] == candidate

        requests = (tmp_path / "model.jsonl").read_text().splitlines()
        assert len(requests) == 4
        history_rows = json.loads(json.loads(requests[-1])[1]["content"])["history"]
        attempt_rows = [row for row in history_rows if row.get("step_key") == "attempt-0:optimize"]
        assert len(attempt_rows) == 1
        assert attempt_rows[0]["base_snapshot_id"] == run.root_id
        assert attempt_rows[0]["snapshot_id"] == candidate
        assert attempt_rows[0]["tier"] == "scratch"
        assert attempt_rows[0]["outcome"] == "rejected_by_gate"
        assert attempt_rows[0]["gate_summary"]["accepted"] is False
        kernel = run._kernel
        assert kernel.journal.get("call:attempt-1:gate:identity") is None
        assert not kernel.archive.evaluation("attempt-1:candidate-val")
        assert not any(
            row["event"]["evaluation_id"].startswith("attempt-1:probe:")
            for row in kernel.archive.query(kind="evaluation_recorded")
        )
    assert len((directory / "target-calls.jsonl").read_text().splitlines()) == 5
    assert result["usage"]["known_tokens"] == 120


@pytest.mark.usefixtures("direct_evaluation")
def test_diagnosis_uses_shared_budget_before_mutation(recipe_config, tmp_path):
    config = advanced_config(recipe_config)
    config["loop"]["budget"]["token_limit"] = 30
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "budget_exhausted"
        assert result["usage"]["known_tokens"] == 30
        diagnosis = OrchestrationRuntime(run._kernel).result("attempt-0:diagnose")
        assert diagnosis.findings[0].task_ids == ("train",)
        assert run._kernel.journal.get("attempt-0:optimize:start:0") is None
    assert len((tmp_path / "model.jsonl").read_text().splitlines()) == 1
    calls = (directory / "target-calls.jsonl").read_text().splitlines()
    assert [json.loads(row)["task"] for row in calls] == ["val", "train"]


def test_failed_probe_is_attempt_failure_not_a_low_score_rejection(recipe_config, tmp_path):
    config = advanced_config(recipe_config)
    config["target"]["adapter"].update(module=__name__, name="FailingProbeTarget")
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert run._kernel.journal.get("call:attempt-0:gate:identity") is None
        assert not run._kernel.archive.evaluation("attempt-0:candidate-val")
    event = result["attempts"][0]["terminal"]["event"]
    assert event["status"] == "failed"
    assert "Train probe failed" in event["reason"]
    calls = [json.loads(line) for line in (tmp_path / "run/target-calls.jsonl").read_text().splitlines()]
    assert len(calls) == 3
    assert sum(call["task"] == "val" for call in calls) == 1


class FailingProbeTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        from corsi.contracts.benchmark import AdapterError

        result = super().execute(snapshot_id, task, timeout=timeout)
        if task.split == "train" and result["output"] == 2:
            raise AdapterError("probe facility failure", retryable=False)
        return result


class AlternateScoreEdit:
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        return fields(config, {})

    def optimize(self, candidate, diagnosis, ctx):
        # Improve the seed once, then propose a worse candidate from the promoted parent.
        score = 2 if b"return 1" in candidate.read_bytes("solver.py") else 0
        candidate.write_bytes("solver.py", f"def solve():\n    return {score}\n".encode())


@pytest.mark.usefixtures("direct_evaluation")
def test_rejection_keeps_promoted_parent_for_next_selection(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = 3
    recipe_config["target"]["adapter"] = dict(module=Target.__module__, name="Target")
    recipe_config["orchestrator"]["operators"]["optimize"] = dict(
        module=__name__,
        name="AlternateScoreEdit",
    )
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        first, second, third = [row["terminal"]["event"] for row in run.run()["attempts"]]
        assert first["status"] == "promoted"
        promoted = first["candidate"]["snapshot_id"]
        assert promoted != run.root_id
        assert second["status"] == "rejected_gate"
        assert second["candidate"]["snapshot_id"] != promoted
        assert second["parent"]["snapshot_id"] == third["parent"]["snapshot_id"] == promoted
