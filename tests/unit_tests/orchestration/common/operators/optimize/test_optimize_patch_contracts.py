# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated optimize configuration patch, skill patch, targeted mutator, and writeback contracts."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, FileState, OperatorContext, ScopeSpec
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.native_agent import NativeOptimize
from corsi.orchestration.operator.optimize.resource_evolution import BoundedPatchOptimize
from corsi.orchestration.operator.optimize.targeted_component_mutator import TargetedComponentMutator
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import CandidateDirectory, FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.orchestration.common.operators.resource_responses import Model as ResourceModel
from tests.unit_tests.orchestration.common.operators.resource_responses import context as resource_context


def test_configuration_patch_rejected_before_any_write(tmp_path):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    root = store.save(
        build_snapshot({"agent.yaml": FileState(b"tools: [shell]\n"), "skills/main.md": FileState(b"Empty")})
    )
    response = json.dumps(
        dict(
            operations=[
                dict(op="write", path="skills/main.md", content="rule"),
                dict(op="write", path="agent.yaml", content="max_turns: 999\n"),
            ]
        )
    )
    with store.edit(root, ScopeGuard(ScopeSpec(["agent.yaml", "skills/**"]))) as candidate:
        with pytest.raises(ValueError, match="resource selections only"):
            BoundedPatchOptimize().optimize(
                candidate, DiagnosisReport(root.snapshot_id, "{}"), resource_context(ResourceModel([response]), {})
            )
        assert candidate.read_bytes("skills/main.md") == b"Empty"


def test_patch_validation_uses_target_resource_schema_and_preserves_liteagent_default():
    from corsi.harness.registry import harness, resource_validator
    from corsi.orchestration.operator.optimize._component_patch import _Patch

    files = {"agent.yaml": b"mode: agent.work.normal\ntools: []\nskills: []\n"}
    candidate = SimpleNamespace(
        list_paths=lambda: list(files),
        read_bytes=files.__getitem__,
        access=lambda p: "editable",
        write_bytes=lambda p, b: files.__setitem__(p, b),
    )
    revised = b"mode: agent.work.normal\ntools: [read_file]\nskills: [format_rules]\n"
    with pytest.raises(ValueError):
        _Patch(candidate, 1).write_bytes("agent.yaml", revised)
    patch = _Patch(candidate, 1, agent_validator=resource_validator(harness("jiuwenswarm").resource_validator))
    patch.write_bytes("agent.yaml", revised)
    assert patch.commit() == ["agent.yaml"] and files["agent.yaml"] == revised


class Workspace:
    def __init__(self):
        self.files = {"main.py": b"old", "other.py": b"unchanged"}

    def list_paths(self):
        return tuple(self.files)

    def access(self, path):
        return "editable" if path in self.files else "hidden"

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, content):
        self.files[path] = content


class Model:
    def __init__(self, operations):
        self.operations = operations
        self.data = None

    async def invoke(self, *, messages):
        self.data = json.loads(messages[1]["content"])
        return SimpleNamespace(content=json.dumps(dict(operations=self.operations)))


@pytest.mark.unit
def test_target_scope_is_checked_before_any_operation_is_applied():
    workspace = Workspace()
    diagnosis = DiagnosisReport(
        "parent",
        "summary",
        (DiagnosticFinding("observed", "hypothesis", (), ("main.py",), ("solver",), ""),),
    )
    operations = [
        dict(op="write", path="main.py", content="new"),
        dict(op="write", path="other.py", content="bad"),
    ]
    model = Model(operations)
    artifacts = {}
    ctx = OperatorContext(call_id="a", llm=model, record=artifacts.__setitem__)
    mutator = TargetedComponentMutator("Improve", {"solver": ["main.py"]})
    with pytest.raises(InvalidOperatorOutput, match="exceeds"):
        mutator.optimize(workspace, diagnosis, ctx)
    assert workspace.files == {"main.py": b"old", "other.py": b"unchanged"}
    assert "mutation-error" in artifacts
    assert model.data["targets"] == ["main.py"]
    model.operations = operations[:1]
    mutator.optimize(workspace, diagnosis, ctx)
    assert workspace.files == {"main.py": b"new", "other.py": b"unchanged"}


@pytest.mark.unit
def test_plain_diagnosis_does_not_silently_expand_to_all_files():
    with pytest.raises(InvalidOperatorOutput, match="structured"):
        TargetedComponentMutator("Improve", {"solver": ["main.py"]}).optimize(
            Workspace(), DiagnosisReport("parent", "plain"), OperatorContext(call_id="a")
        )


@pytest.mark.unit
def test_focus_paths_without_components_targets_only_editable_paths():
    workspace = Workspace()
    diagnosis = DiagnosisReport(
        "parent",
        "update main",
        (DiagnosticFinding("observed", "hypothesis", (), ("main.py",), (), ""),),
    )
    model = Model([dict(op="write", path="main.py", content="focused")])
    artifacts = {}
    ctx = OperatorContext(call_id="a", llm=model, record=artifacts.__setitem__)
    TargetedComponentMutator("Improve", {"solver": ["main.py"]}).optimize(workspace, diagnosis, ctx)
    assert workspace.files == {"main.py": b"focused", "other.py": b"unchanged"}
    assert model.data["targets"] == ["main.py"]


class WorkerPromptWritebackTests(unittest.TestCase):
    def model(self, complete=True):
        calls = []

        async def invoke(**kwargs):
            calls.append(kwargs)
            files = dict(kwargs.get("files", {}))
            if files:
                files["prompts/system.md"] = b"updated"
            return dict(
                output="diagnosis",
                files=files,
                error=None,
                records=[],
                agent_usage=dict(complete=complete, usage=dict(input_tokens=4, output_tokens=2), call_count=1),
            )

        return SimpleNamespace(invoke=invoke), calls

    def test_optimize_only_writes_prompt_and_rejects_incomplete_usage(self):
        for complete in (True, False):
            with self.subTest(complete=complete), TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "prompts").mkdir()
                (root / "prompts/system.md").write_bytes(b"original")
                (root / "hidden.txt").write_bytes(b"private")
                candidate = CandidateDirectory(root, "parent", ScopeGuard(ScopeSpec(("prompts/system.md",))))
                model, calls = self.model(complete)
                ctx = OperatorContext(call_id="one", config={}, llm=model)
                if complete:
                    NativeOptimize().optimize(candidate, DiagnosisReport("parent", "train only"), ctx)
                else:
                    with self.assertRaises(ValueError):
                        NativeOptimize().optimize(candidate, DiagnosisReport("parent", "train only"), ctx)
                self.assertEqual(set(calls[0]["files"]), {"prompts/system.md"})
                self.assertEqual(
                    candidate.read_bytes("prompts/system.md"),
                    b"updated" if complete else b"original",
                )
