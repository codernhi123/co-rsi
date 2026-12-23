# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Nonexecuting syntax checks and required entry validation."""

import pytest

from corsi.contracts.interfaces import FilterContext
from corsi.contracts.models import FileChange, ScopeSpec, ScopeView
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
    result = ResourceGuard().check(parent, child, (FileChange("x.py", "added"),), {}, guard_context(child))
    assert result.accepted is accepted
    if not accepted:
        assert "x.py" in result.reason


def guard_context(candidate, scope=None):
    return FilterContext(
        call_id="a",
        scope=scope or ScopeSpec(("**",)),
        inputs=dict(candidate_values=dict(candidate.files), reference_values=[]),
    )


def test_required_entries_and_no_python_changes():
    parent = ScopeView("p", {})
    child = ScopeView("c", {"x.py": b""})
    ctx = guard_context(child)
    assert not ResourceGuard({"x.py": True}).check(parent, child, (), {}, ctx).accepted
    assert not ResourceGuard({"missing.py": False}).check(parent, child, (), {}, ctx).accepted
    assert "checked_files=0" in ResourceGuard({"x.py": False}).check(parent, child, (), {}, ctx).reason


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
    verdict = ResourceGuard().check(parent, candidate, (FileChange(path, kind),), {}, guard_context(candidate, scope))
    assert verdict.accepted is (access is None)
    if access is not None:
        assert verdict.reason == f"Scope forbids {kind} of {path}: {access}"


def test_missing_managed_dependencies_raise():
    scope = None
    view = ScopeView("p", {"file": b"text"})
    ctx = FilterContext(call_id="filter", scope=scope)
    with pytest.raises(InvalidOperatorOutput, match="managed Recipe Scope|managed candidate comparison"):
        ResourceGuard().check(view, view, (), {}, ctx)
