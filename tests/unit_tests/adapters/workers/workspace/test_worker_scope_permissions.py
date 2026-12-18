# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Worker staging enforces readonly precedence before dispatch and writeback."""

import asyncio
from types import SimpleNamespace

import pytest

from corsi.adapters.workers.workspace.staging import ScopeSpec, edit_existing, scope_guard


def test_worker_overlap_default_deny_and_hidden_files(tmp_path):
    for name in ("edit.txt", "readonly.txt", "private.txt", "unmatched.txt"):
        (tmp_path / name).write_text(name)
    scope = ScopeSpec(
        ["edit.txt", "readonly.txt", "private.txt"],
        ["readonly.txt", "private.txt"],
        ["private.txt", "outside/**"],
    )
    record = dict(usage=SimpleNamespace(usage_unknown=False), written_paths=[])

    async def invoke(stage, instruction):
        assert sorted(p.name for p in stage.iterdir()) == ["edit.txt", "readonly.txt"]
        assert record["editable_paths"] == ["edit.txt"]
        (stage / "edit.txt").write_text("changed")

    assert asyncio.run(edit_existing(tmp_path, "", scope, record, invoke, lambda: [])) == ["edit.txt"]
    assert (tmp_path / "edit.txt").read_text() == "changed"
    assert (tmp_path / "private.txt").read_text() == "private.txt"
    assert (tmp_path / "unmatched.txt").read_text() == "unmatched.txt"


def test_worker_rejects_editable_readonly_overlap_write(tmp_path):
    (tmp_path / "edit").write_text("original")
    (tmp_path / "read").write_text("original")
    scope = ScopeSpec(["edit", "read"], ["read"], [])
    record = dict(usage=SimpleNamespace(usage_unknown=False), written_paths=[])

    async def invoke(stage, instruction):
        (stage / "read").write_text("forbidden")

    with pytest.raises(ValueError, match="outside editable scope"):
        asyncio.run(edit_existing(tmp_path, "", scope, record, invoke, lambda: []))
    assert (tmp_path / "read").read_text() == "original"


def test_worker_scope_accepts_canonical_scope_without_executable_opt_in():
    scope = ScopeSpec(
        editable_globs=[".git/config", ".mcp.json", "prompt.txt"],
        readonly_globs=[],
        no_access_globs=[],
        allow_executable_agent_config=[],
    )
    guard = scope_guard(scope)

    assert guard.resolve(".git/config") == "no_access"
    assert guard.resolve(".mcp.json") == "readonly"
    assert guard.resolve("prompt.txt") == "editable"


def test_worker_scope_rejects_editable_executable_config_without_sandbox_only_execution():
    scope = ScopeSpec([".mcp.json"], [], [], allow_executable_agent_config=[".mcp.json"])
    with pytest.raises(ValueError, match="requires a sandbox-only Worker"):
        scope_guard(scope)
