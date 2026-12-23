# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paper task behavior with the managed artifact operators."""

import hashlib

import pytest

from corsi.contracts.models import SurfaceSpec
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.artifact import ArtifactPatch, changed_lines
from corsi.orchestration.operator.optimize.llm_patch_mutator import FileOperationError
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import CandidateDirectory
from examples.paper_refinement.src.task import acceptance_checks, section_kind
from tests.unit_tests.examples.paper_refinement.revision_cases import CONCL, case_files, located, mutate, patch_config

SURFACE = ScopeGuard(SurfaceSpec(("main.tex", "sections/*.tex"), ("evidence/**", "refs.bib"), ()))


OLD, NEW = "$1.3\\times$ speedup", "$1.8\\times$ speedup"


pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "cand"
    for path, data in case_files().items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return CandidateDirectory(root, "parent", SURFACE)


def digest(workspace, path):
    return hashlib.sha256(workspace.read_bytes(path)).hexdigest()


def test_evidence_write_is_a_mutation_failure(workspace):  # PAPER-V02
    before = digest(workspace, "evidence/numbers.json")
    with pytest.raises(FileOperationError, match="outside"):
        mutate(
            workspace,
            located(CONCL),
            [
                dict(op="replace", path=CONCL, old_text=OLD, new_text=NEW),
                dict(op="write", path="evidence/numbers.json", content="{}"),
            ],
        )
    assert digest(workspace, "evidence/numbers.json") == before
    assert OLD.encode() in workspace.read_bytes(CONCL)  # nothing applied


@pytest.mark.parametrize(
    "operations,kw,match",
    [
        ([dict(op="write", path="sections/new.tex", content="x")], {}, "outside"),
        (
            [dict(op="replace", path=CONCL, old_text=OLD, new_text=NEW + "\n" * 5)],
            dict(max_patch_lines=3),
            "max_patch",
        ),
    ],
)
def test_operation_policy_failures(workspace, operations, kw, match):  # PAPER-V19
    original = workspace.read_bytes(CONCL)
    with pytest.raises(FileOperationError, match=match):
        mutate(workspace, located(CONCL), operations, **kw)
    assert workspace.read_bytes(CONCL) == original


def test_diagnosis_without_paths_fails_before_model_call(workspace):  # PAPER-V19
    with pytest.raises(InvalidOperatorOutput, match="located"):
        mutate(workspace, located(), [dict(op="replace", path=CONCL, old_text=OLD, new_text=NEW)])
    with pytest.raises(InvalidOperatorOutput, match="located"):  # observable-only paths do not count
        mutate(workspace, located("evidence/numbers.json"), [])


def test_helpers_and_config(tmp_path):
    assert section_kind("main.tex") == "abstract" and section_kind("sections/related.tex") == "related"
    assert section_kind("sections/experiments.tex") == "experiments" and section_kind("x/appendix.tex") is None
    assert changed_lines("a\nb\n", "a\nc\n") == 2
    cfg = ArtifactPatch.normalize_config(patch_config(), base_dir=tmp_path)["parameters"]
    assert cfg["max_patch_lines"] == 400 and cfg["section_guides"] is True and cfg["self_critique"] is False
    with pytest.raises(ValueError):
        ArtifactPatch.normalize_config(patch_config(max_patch_lines=0), base_dir=tmp_path)
    with pytest.raises(ValueError):
        ArtifactPatch.normalize_config(patch_config(section_guides="yes"), base_dir=tmp_path)
    assert acceptance_checks("x\n## Acceptance checks\n1. a\n- b\n## Next\n- c") == ["a", "b"]
