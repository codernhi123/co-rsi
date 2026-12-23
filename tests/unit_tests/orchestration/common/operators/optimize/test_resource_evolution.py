# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource policy, edits, Train projection and frozen resource integrity."""

import json

import pytest

from corsi.contracts.models import DiagnosisReport, FileState, ScopeSpec
from corsi.orchestration.operator.optimize import skill_patch
from corsi.orchestration.operator.optimize.resource_evolution import BoundedPatchOptimize
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context, edit


@pytest.mark.parametrize(
    "body",
    [
        {"edits": [edit(path="tools/shell.py")]},
        {"edits": [edit(path="skills/../secret")]},
        {"edits": [edit(op="replace", target="")]},
    ],
)
def test_skill_protocol_rejects_bad_paths_and_operations(body):
    with pytest.raises(ValueError):
        skill_patch.parse(json.dumps(body))


def test_skill_edits_atomic_and_protect_guidance():
    original = {"skills/main.md": "Rule\n" + skill_patch.START + "\nkeep\n" + skill_patch.END}
    with pytest.raises(ValueError, match="exactly once"):
        skill_patch.apply(
            original,
            skill_patch.parse(json.dumps(dict(edits=[edit(), edit(op="delete", target="missing")]))),
            4,
        )
    assert original["skills/main.md"].startswith("Rule\n")
    with pytest.raises(ValueError, match="slow-update"):
        skill_patch.apply(
            original,
            skill_patch.parse(json.dumps(dict(edits=[edit(op="replace", target="keep")]))),
            4,
        )
    created = skill_patch.apply(
        original, skill_patch.parse(json.dumps(dict(edits=[edit(path="skills/new/SKILL.md")]))), 4
    )
    assert "skills/new/SKILL.md" in created
    with pytest.raises(ValueError):
        skill_patch.ranked('{"selected_indices":[true]}', 2, 1)
    with pytest.raises(ValueError, match="Duplicate"):
        skill_patch.parse('{"edits":[],"edits":[]}')


def test_joint_patch_changes_two_resources_and_rejects_no_access_batch(tmp_path):
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    root = store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"Initial"),
                "skills/main.md": FileState(b"Empty"),
                "tools/a.py": FileState(b"fixed"),
            }
        )
    )
    scope = ScopeGuard(ScopeSpec(["prompts/system.md", "skills/**"], [], ["tools/**"]))
    operations = [
        dict(op="write", path="prompts/system.md", content="Prompt"),
        dict(op="write", path="skills/main.md", content="Skill"),
    ]
    model = Model([json.dumps(dict(operations=operations))])
    with store.edit(root, scope) as candidate:
        BoundedPatchOptimize().optimize(candidate, DiagnosisReport(root.snapshot_id, "{}"), context(model, {}))
        result = store.create_candidate(root, candidate)
    assert result.snapshot.files["skills/main.md"].content == b"Skill"
    assert result.snapshot.files["prompts/system.md"].content == b"Prompt"
    operations[1]["path"] = "tools/a.py"
    with store.edit(root, scope) as candidate:
        with pytest.raises(ValueError, match="non-editable"):
            BoundedPatchOptimize().optimize(
                candidate,
                DiagnosisReport(root.snapshot_id, "{}"),
                context(Model([json.dumps(dict(operations=operations))]), {}),
            )
        assert candidate.read_bytes("prompts/system.md") == b"Initial"


def test_joint_response_with_extra_closers_is_rejected_without_partial_write(tmp_path):
    from corsi.contracts.validation import InvalidOperatorOutput

    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    root = store.save(
        build_snapshot({"prompts/system.md": FileState(b"Initial"), "skills/main.md": FileState(b"Empty")})
    )
    scope = ScopeGuard(ScopeSpec(["prompts/system.md", "skills/**"]))
    response = json.dumps(dict(operations=[dict(op="write", path="skills/main.md", content="general rule")])) + "]}"
    model = Model([response])
    with store.edit(root, scope) as candidate:
        with pytest.raises(InvalidOperatorOutput, match="Extra data"):
            BoundedPatchOptimize().optimize(candidate, DiagnosisReport(root.snapshot_id, "{}"), context(model, {}))
        assert candidate.read_bytes("skills/main.md") == b"Empty"
    assert "balanced JSON object" in model.requests[0]["instruction"]
