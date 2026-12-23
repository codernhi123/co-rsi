# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Structured mutation operations and model response handling."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import DiagnoseContext, OptimizeContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.raw_passthrough import RawPassthrough
from corsi.orchestration.operator.optimize.direct_llm_patch import (
    DirectLLMPatch,
    FileOperationError,
    apply_operations,
    parse_operations,
)

pytestmark = pytest.mark.unit


def test_operations_apply_sequentially_and_keep_modes(solver_workspace):
    store, root, scope = solver_workspace
    ops = [
        dict(op="replace", path="main.py", old_text="return 1", new_text="return 2"),
        dict(op="replace", path="main.py", old_text="return 2", new_text="return 3"),
        dict(op="write", path="new.py", content="pass"),
        dict(op="delete", path="new.py"),
        dict(op="write", path="new.py", content=""),
    ]
    with store.edit(root, scope) as candidate:
        apply_operations(candidate, parse_operations(json.dumps(dict(operations=ops))))
        result = store.create_candidate(root, candidate)
    assert result.snapshot.files["main.py"].content.endswith(b"return 3\n")
    assert result.snapshot.files["main.py"].executable
    assert result.snapshot.files["new.py"].content == b"" and not result.snapshot.files["new.py"].executable
    assert result.snapshot.files["secret.txt"] == root.files["secret.txt"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        '{"operations":[],"operations":[]}',
        '{"operations":[{"op":"write","path":"../x","content":"x"}]}',
    ],
)
def test_invalid_operation_structure(text):
    with pytest.raises(InvalidOperatorOutput):
        parse_operations(text)


def test_empty_response_with_length_reason_reports_token_exhaustion(solver_workspace):
    store, root, scope = solver_workspace
    diagnosis = RawPassthrough().diagnose(
        store.view(root, scope),
        dict(split="train", snapshot_id=root.snapshot_id),
        DiagnoseContext(call_id="a"),
    )
    records = {}

    class Model:
        async def invoke(self, **kwargs):
            return SimpleNamespace(content="", finish_reason="length")

    with store.edit(root, scope) as candidate:
        before = candidate.read_bytes("main.py")
        with pytest.raises(InvalidOperatorOutput, match="token limit exhausted"):
            DirectLLMPatch("Improve").optimize(
                candidate,
                diagnosis,
                OptimizeContext(call_id="a", model=Model(), record=records.__setitem__),
            )
        assert candidate.read_bytes("main.py") == before
    assert records["mutation-response"]["content"] == ""
    assert "token limit exhausted" in records["mutation-error"]["reason"]


def test_replace_requires_one_match(solver_workspace):
    old = "missing"
    store, root, scope = solver_workspace
    with store.edit(root, scope) as candidate:
        with pytest.raises(FileOperationError):
            apply_operations(candidate, [dict(op="replace", path="main.py", old_text=old, new_text="")])


def test_overlapping_replace_is_not_unique(solver_workspace):
    store, root, scope = solver_workspace
    with store.edit(root, scope) as candidate:
        candidate.write_bytes("main.py", b"aaa")
        with pytest.raises(FileOperationError, match="exactly once"):
            apply_operations(candidate, [dict(op="replace", path="main.py", old_text="aa", new_text="b")])


def test_missing_file_and_binary_text_operations_fail(solver_workspace):
    store, root, scope = solver_workspace
    with store.edit(root, scope) as candidate:
        with pytest.raises(FileOperationError):
            apply_operations(candidate, [dict(op="delete", path="new.py")])
        candidate.write_bytes("main.py", b"\xff")
        with pytest.raises(FileOperationError):
            apply_operations(candidate, [dict(op="write", path="main.py", content="replacement")])
