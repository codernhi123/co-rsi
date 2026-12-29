# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed mutation commits, model receipts and workspace limits."""

import json

import pytest

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.snapshot_store import ScopeViolation
from tests.support.operator_pipeline import make_kernel


@pytest.mark.parametrize(
    ("operations", "kind"),
    [
        ([dict(op="write", path="reference.txt", content="bad")], "ScopeViolation"),
        (
            [
                dict(op="write", path="main.py", content="partial"),
                dict(op="replace", path="main.py", old_text="absent", new_text="x"),
            ],
            "FileOperationError",
        ),
    ],
)
def test_failed_mutation_batch_never_commits_partial_candidate(tmp_path, operations, kind):
    kernel, root = make_kernel(tmp_path, response=json.dumps(dict(operations=operations)))
    snapshots = set(kernel.snapshots.directory.iterdir())
    expected_exc = ScopeViolation if kind == "ScopeViolation" else ExecutionFailed
    with pytest.raises(expected_exc, match=kind):
        call_optimize(kernel, root.snapshot_id)
    assert set(kernel.snapshots.directory.iterdir()) == snapshots
    assert kernel.journal.get("call:attempt-0:optimize:terminal")["status"] == "failed"
    assert kernel.journal.get("attempt-0:optimize") is None
    assert list(kernel.archive.directory.glob("executions/*/artifacts/mutation-error.json"))
    assert kernel.snapshots.load(root.snapshot_id) == root


def test_model_invalid_response_is_saved_without_candidate(tmp_path):
    kernel, root = make_kernel(tmp_path, response="not JSON")
    with pytest.raises(InvalidOperatorOutput, match="InvalidOperatorOutput"):
        call_optimize(kernel, root.snapshot_id)
    terminal = kernel.journal.get("call:attempt-0:optimize:terminal")
    assert terminal["status"] == "failed"
    assert kernel.journal.get("attempt-0:optimize") is None
    assert kernel.meter.summary()["known_tokens"] == 30
    artifact = next(kernel.archive.directory.glob("executions/*/artifacts/mutation-response.json"))
    assert json.loads(artifact.read_text())["content"] == "not JSON"


def test_model_retry_uses_new_execution_and_counts_failed_call(tmp_path):
    kernel, root = make_kernel(tmp_path, model_failures=1)
    result = call_optimize(kernel, root.snapshot_id)
    candidate = kernel.snapshots.load(result["snapshot_id"])
    assert candidate.parent_id == root.snapshot_id
    assert candidate.files["main.py"].content.endswith(b"return 2\n")
    assert kernel.meter.summary()["known_tokens"] == 60
    assert len((tmp_path / "model.jsonl").read_text().splitlines()) == 2
    first = kernel.journal.get("attempt-0:optimize:execution:0")
    second = kernel.journal.get("attempt-0:optimize:execution:1")
    assert first["status"] == "failed" and second["status"] == "completed"
    assert first["execution_id"] != second["execution_id"]


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("outcome", ["limit", "success"])
def test_managed_workspace_counts_each_write_and_commits_only_complete_batch(recipe_config, tmp_path, outcome):
    from corsi.kernel.assembly import create_run
    from corsi.kernel.recipe import normalize_recipe

    recipe_config["worker"] = None
    recipe_config["orchestrator"]["operators"]["optimize"] = {
        "module": "tests.support.workspace_edit",
        "name": "WorkspaceEdit",
        "config": {"fail_after_first": outcome == "failure"},
        "workspace": {"max_operations": 1 if outcome == "limit" else 2},
    }
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        kernel = run._kernel
        root = kernel.snapshots.load(run.root_id)
        if outcome == "success":
            result = call_optimize(kernel, run.root_id)
            candidate = kernel.snapshots.load(result["snapshot_id"])
            assert candidate.parent_id == run.root_id
            assert candidate.files["solver.py"].content.endswith(b"return 3\n")
        else:
            expected = "exceeds edit budget" if outcome == "limit" else "failure after first write"
            with pytest.raises(ExecutionFailed, match=expected):
                call_optimize(kernel, run.root_id)
            assert kernel.journal.get("call:attempt-0:optimize:terminal")["status"] == "failed"
            assert kernel.journal.get("attempt-0:optimize") is None
        assert kernel.snapshots.load(run.root_id) == root
        (first_write,) = kernel.archive.directory.glob("executions/*/artifacts/first-write.json")
        assert json.loads(first_write.read_bytes()) == {"path": "solver.py"}
        assert not list((kernel.archive.directory / "workspaces").iterdir())


def call_optimize(kernel, parent):
    from corsi.contracts.models import EditTask

    runtime = OrchestrationRuntime(kernel)
    attempt = "attempt-0"
    runtime.start(attempt, parent=parent)
    cand_snap, _receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.resolve_operators()["optimize"],
        slot="optimize",
        request=EditTask(instruction="Improve the solver"),
    )
    return {"snapshot_id": cand_snap.snapshot_id}
