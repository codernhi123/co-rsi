# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Nonexecuting syntax checks and required entry validation."""

from types import SimpleNamespace

import pytest

from corsi.contracts.models import FileChange, OperatorContext, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "source,accepted",
    [
        (b"raise RuntimeError('not executed')", True),
        (b"def bad(:", False),
    ],
)
def test_syntax_compile_is_nonexecuting(source, accepted):
    parent, child = ScopeView("p", {}), ScopeView("c", {"x.py": source})
    result = ResourceGuard().check(
        parent,
        child,
        (FileChange("x.py", "added"),),
        {},
        guard_context(),
        candidate_values=dict(child.files),
        reference_values=(),
    )
    assert result.accepted is accepted
    if not accepted:
        assert "x.py" in result.reason


def guard_context(scope=None):
    return OperatorContext(
        call_id="a",
        state=SimpleNamespace(scope_spec=scope or ScopeSpec(("**",))),
    )


def test_required_entries_and_no_python_changes():
    parent = ScopeView("p", {})
    child = ScopeView("c", {"x.py": b""})
    ctx = guard_context()
    values = dict(child.files)
    assert not ResourceGuard({"x.py": True}).check(
        parent, child, (), {}, ctx, candidate_values=values, reference_values=()
    ).accepted
    assert not ResourceGuard({"missing.py": False}).check(
        parent, child, (), {}, ctx, candidate_values=values, reference_values=()
    ).accepted
    assert "checked_files=0" in ResourceGuard({"x.py": False}).check(
        parent, child, (), {}, ctx, candidate_values=values, reference_values=()
    ).reason


@pytest.mark.parametrize(
    "kind,path,access",
    [
        ("added", "future.txt", None),
        ("modified", "fixed.txt", "readonly"),
        ("added", "private.txt", "no_access"),
    ],
)
def test_actual_changes_follow_resolved_scope_without_backend(kind, path, access):
    scope = ScopeSpec(("future.txt", "old.txt", "private.txt"), ("fixed.txt",), ("private.txt",))
    before = {} if kind == "added" else {path: b"before"}
    after = {} if kind == "deleted" else {path: b"after"}
    parent, candidate = ScopeView("p", before), ScopeView("c", after)
    verdict = ResourceGuard().check(
        parent,
        candidate,
        (FileChange(path, kind),),
        {},
        guard_context(scope),
        candidate_values=dict(candidate.files),
        reference_values=(),
    )
    assert verdict.accepted is (access is None)
    if access is not None:
        assert verdict.reason == f"Scope forbids {kind} of {path}: {access}"


def test_missing_managed_dependencies_raise():
    scope = None
    view = ScopeView("p", {"file": b"text"})
    ctx = OperatorContext(call_id="filter", state=SimpleNamespace(scope_spec=scope))
    with pytest.raises(InvalidOperatorOutput, match="managed Recipe Scope|managed candidate comparison"):
        ResourceGuard().check(view, view, (), {}, ctx)
