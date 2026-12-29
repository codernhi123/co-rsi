# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static checks and AHE rejection behavior for Normal prompt edits."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.algorithm.ahe.orchestrator import _step
from corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_native_filter import (
    PROMPT_PATH,
    JiuwenAutoSaddlerFilter,
    JiuwenNativePromptFilter,
)
from corsi.contracts.models import FileChange, OperatorContext, ScopeSpec, ScopeView

pytestmark = pytest.mark.unit
ROOT = b"""SYSTEM_PROMPT = ("abcdefghij")
BASH_DESCRIPTION = "Search with {search_tool}"
READ_FILE_DESCRIPTION = "Read with {search_tool}"
READ_FILE_LIMIT_DESCRIPTION = "Maximum lines per request"
SKILL_TOOL_DESCRIPTION = "Fixed"
"""
TRAIN = dict(conditions=dict(tasks=[("sympy__sympy-123",)]), evaluation_id="parent-train")


def check(content, *, parent=ROOT, declared=PROMPT_PATH, autosaddler=False):
    before = ScopeView("parent", {PROMPT_PATH: parent})
    after = ScopeView("candidate", {PROMPT_PATH: content})
    ctx = OperatorContext(
        call_id="filter",
        state=SimpleNamespace(scope_spec=ScopeSpec((PROMPT_PATH,))),
    )
    operator = JiuwenAutoSaddlerFilter() if autosaddler else JiuwenNativePromptFilter()
    return operator.check(
        before,
        after,
        (FileChange(PROMPT_PATH, "modified"),),
        TRAIN,
        ctx,
        candidate_values=dict(after.files),
        reference_values=({PROMPT_PATH: ROOT}, dict(before.files)),
        declared_paths=[declared],
    )


def test_autosaddler_needs_no_ahe_manifest_but_keeps_source_checks():
    edit = ROOT.replace(b"abcdefghij", b"test first")
    assert check(edit, declared=None, autosaddler=True).accepted
    assert not check(edit + b"import os\n", declared=None, autosaddler=True).accepted


@pytest.mark.parametrize(
    "new",
    [b"abcdefghijklm", b"fix the bug", b"test first"],
)
def test_valid_edit(new):
    assert check(ROOT.replace(b"abcdefghij", new)).accepted


@pytest.mark.parametrize(
    "old,new",
    [
        (b"Fixed", b"Changed"),
        (b'"abcdefghij"', b"get_prompt()"),
        (b'"abcdefghij"', b'"broken'),
        (b"abcdefghij", b"   "),
        (b"abcdefghij", b"abcdefghijklmN"),
        (b"abcdefghij", b"SWE-bench"),
        (b"abcdefghij", b"symPy"),
        (b"abcdefghij", b"a__b-123"),
        (b"abcdefghij", b"{new}"),
        (b"{search_tool}", b"{search_tool!r}"),
        (b"{search_tool}", b"{search_tool"),
        (b"{search_tool}", b"grep"),
    ],
)
def test_invalid_edit(old, new):
    assert not check(ROOT.replace(old, new)).accepted


def test_history_and_manifest():
    longer = ROOT.replace(b"abcdefghij", b"abcdefghijklm")
    assert not check(ROOT + b"# formatting only\n").accepted
    assert not check(longer + b"import sys\n").accepted
    assert not check(longer + b'SYSTEM_PROMPT = "x"\n').accepted
    assert not check(longer, declared="other.py").accepted
    assert not check(longer + b"\n", parent=longer).accepted
    assert not check(longer.replace(b"abcdefghijklm", b"abcdefghijklmN"), parent=longer).accepted


def test_rejection_skips_candidate_evaluation_and_keeps_parent():
    from corsi.contracts.models import EditReceipt

    runtime = Mock(run_id="test", config=dict(primary_metric="score", run_seed=1))
    runtime.load_record.return_value = None
    runtime.tasks = [SimpleNamespace(split="train", task_id="sympy__sympy-123", public_input={})]
    runtime.resolve_operators.return_value = {
        "rollout": "rollout",
        "diagnose": "diagnose",
        "optimize": "optimize",
        "filter": "filter",
    }
    runtime.state.view.side_effect = lambda sid: sid
    runtime.state.diff.return_value = SimpleNamespace(files=())
    rejection = check(ROOT.replace(b"abcdefghij", b"SWE-bench"))
    runtime.compute.side_effect = [TRAIN, {}, rejection]
    runtime.rollout.return_value = SimpleNamespace(report=TRAIN)
    runtime.edit.return_value = (SimpleNamespace(snapshot_id="candidate"), EditReceipt(changed_paths=("p.py",)))
    current, _, _, declined = _step(runtime, {}, 1, "parent", TRAIN, None, [], ["parent"])
    assert current == "parent"
    assert declined[-1]["problem"] == rejection.reason
    assert runtime.finish_attempt.call_args.args[1] == "rejected_filter"
    runtime.evaluate.assert_not_called()
    runtime.activate.assert_not_called()
