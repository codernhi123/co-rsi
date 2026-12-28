# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Platform scheduling dimensions and immutable shared workspace contracts."""

import base64
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.orchestration.execution import (
    IndependentExecution,
    execution_options,
    normalize_execution,
    validate_execution,
)
from corsi.orchestration.workspaces import collect_files, materialize, normalize_workspace, validate_files


def options(**values):
    return execution_options(normalize_execution(values))


def state(*phases):
    return dict(
        stop=None,
        next=len(phases),
        delivered=1,
        batch_open=bool(phases),
        jobs={str(i): dict(phase=p) for i, p in enumerate(phases)},
    )


def test_independent_delivery_replenishes_but_terminal_waits_for_gate():
    live = state("evaluation", "optimize")
    shared = dict(parallelism=2, advancement="independent")
    assert IndependentExecution._can_admit(live, 10, options(**shared, replenish_after="delivery"))
    assert not IndependentExecution._can_admit(live, 10, options(**shared, replenish_after="terminal"))
    assert IndependentExecution._can_admit(state("gate"), 10, options(**shared, replenish_after="terminal"))


def test_barrier_waits_for_entire_batch_even_when_one_slot_is_free():
    config = options(parallelism=4)
    assert not IndependentExecution._can_admit(state("evaluation"), 10, config)
    empty = state()
    assert IndependentExecution._can_admit(empty, 10, config)


@pytest.mark.parametrize(
    "config",
    [
        dict(parallelism=0),
        dict(parallelism=True),
        dict(advancement="async"),
        dict(replenish_after="diagnose"),
        dict(replenish_after="delivery"),
        dict(workspace=dict(contributions="yes")),
        dict(parallelism=4, limits=dict(pending_candidates=2)),
    ],
)
def test_invalid_platform_policy_is_rejected(config):
    with pytest.raises(ValueError):
        normalize_execution(config)


def test_capacity_and_delivery_target_checked_before_launch():
    with pytest.raises(ValueError, match="parallelism"):
        validate_execution(
            normalize_execution(dict(parallelism=4)), dict(max_attempts=10, scheduling=dict(parallelism=1))
        )
    with pytest.raises(ValueError, match="quota"):
        validate_execution(normalize_execution(dict(max_deliveries=8)), dict(max_attempts=5))


def test_recipe_keeps_operator_bindings_and_platform_policy_separate(recipe_config, tmp_path):
    from copy import deepcopy

    from corsi.kernel.recipe import normalize_recipe

    baseline = normalize_recipe(recipe_config, base_dir=tmp_path, components=False)
    config = deepcopy(recipe_config)
    config["execution"] = dict(parallelism=2)
    config["loop"]["scheduling"] = dict(quotas=dict(search=dict(frontier=3)))
    recipe = normalize_recipe(config, base_dir=tmp_path, components=False)
    assert recipe.config["orchestrator"] == baseline.config["orchestrator"]
    assert recipe.config["execution"]["parallelism"] == 2
    restored = normalize_recipe(recipe.config, base_dir=tmp_path, components=False, frozen=True)
    assert restored.config == recipe.config
    config["orchestrator"].update(use="pipeline", config={})
    with pytest.raises(ValueError, match="requires the default"):
        normalize_recipe(config, base_dir=tmp_path, components=False)


def test_reference_bytes_are_frozen_and_cross_branch_contributions_are_read_only(tmp_path):
    reference = tmp_path / "docs"
    reference.mkdir()
    (reference / "guide.md").write_text("original")
    policy = normalize_workspace(dict(references=dict(docs=str(reference)), contributions=True))
    (reference / "guide.md").write_text("changed")
    assert normalize_workspace(policy, frozen=True) == policy
    assert normalize_workspace(policy) == policy
    before = materialize("test-refs", "attempt-0", "diagnose", policy, {})
    notes = {"attempt-0/diagnose": {"note.txt": base64.b64encode(b"mechanism A").decode()}}
    after = materialize("test-refs", "attempt-1", "optimize", policy, notes)
    old = Path(before["path"])
    new = Path(after["path"])
    assert (old / "references/docs/guide.md").read_text() == "original"
    assert not (old / "contributions").exists()
    assert (new / "contributions/attempt-0/diagnose/note.txt").read_text() == "mechanism A"
    assert materialize("test-refs", "attempt-1", "optimize", policy, notes) == after
    assert before["view_id"] != after["view_id"]
    import shutil

    shutil.rmtree(new)
    restored = materialize("test-refs", "attempt-1", "optimize", policy, notes)
    assert restored == after
    assert (Path(restored["path"]) / "contributions/attempt-0/diagnose/note.txt").read_text() == "mechanism A"


@pytest.mark.parametrize("path", ["../secret", "/absolute", "a/../b", "a\\b", "C:/file", "a//b"])
def test_shared_publication_rejects_unsafe_paths(path):
    with pytest.raises(ValueError):
        validate_files({path: "eA=="}, max_bytes=100, max_files=10)


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({"a": "eHg="}, id="exceeds-max-bytes"),
        pytest.param({"a": "eA==", "a/b": "eA=="}, id="file-dir-conflict"),
        pytest.param({"a": "not base64"}, id="invalid-base64"),
    ],
)
def test_shared_file_limits_and_file_directory_conflicts(files):
    with pytest.raises(ValueError):
        validate_files(files, max_bytes=1, max_files=2)


@pytest.mark.skipif(os.name != "posix", reason="Sandboxed Windows does not permit hardlink creation")
def test_hardlink_publication_is_rejected(tmp_path):
    (tmp_path / "source").write_text("one")
    os.link(tmp_path / "source", tmp_path / "linked")
    with pytest.raises(ValueError, match="unlinked"):
        collect_files(tmp_path, max_bytes=100, max_files=10)


def test_own_diagnosis_publication_visible_to_optimize_without_changing_candidate():
    rt = Mock()
    rt.context.return_value = SimpleNamespace(inputs={})
    rt.publish_workspace_contribution.return_value = {"note": "eA=="}
    scheduler = IndependentExecution()
    scheduler.workspace_policy = normalize_workspace(dict(contributions=True))
    rt.prepare_shared_workspace.return_value = {"path": "frozen"}
    live = dict(nodes={"attempt-0": {}}, jobs={"attempt-0": dict(phase="diagnose", parent="validated", history=())})
    scheduler._advance(rt, live, "attempt-0", SimpleNamespace(summary="Direction: A", plan=""))
    assert rt.prepare_shared_workspace.call_args.args[-1] == {"attempt-0/diagnose": {"note": "eA=="}}
    assert live["jobs"]["attempt-0"]["extra"]["workspace"]["path"] == "frozen"
