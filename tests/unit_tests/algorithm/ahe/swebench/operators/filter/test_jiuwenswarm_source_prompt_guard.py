# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from types import SimpleNamespace

import pytest

from corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_source_prompt_guard import (
    JiuwenSourcePromptGuard,
)
from corsi.contracts.interfaces import FilterContext
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.substrate.sandbox.gateways.chat import system_behavior_digest

PROMPT_BUILDER = "harness/prompt.py"
PROMPT_SOURCE = dict(path=PROMPT_BUILDER, symbols=["_task_execution_prompt"])


def observation(identity, workspace, guidance="", *, runtime_directory="runs"):
    text = f"Repair the repository at /tmp/corsi-jiuwenswarm-{workspace}/{runtime_directory}/jw_{identity}/d."
    return system_behavior_digest([dict(role="system", content=text + guidance)])


def audited_trace(digest):
    return [dict(type="model_usage", agent_id="trusted-gateway", request_audit=dict(system_behavior_sha256=digest))]


def report(snapshot, digest):
    return dict(
        snapshot_id=snapshot,
        split="train",
        complete=True,
        conditions=dict(tasks=[["train-task", "content-id"]], grader="official"),
        items=[
            dict(
                task_id="train-task",
                repetition=0,
                status="graded",
                score_source="graded",
                calls=[
                    dict(stage="execute", result=dict(status="failed", output=dict(trace=audited_trace("0" * 64)))),
                    dict(stage="execute", result=dict(status="completed", output=dict(trace=audited_trace(digest)))),
                    dict(stage="grade", result=dict(scores=dict(resolved=1))),
                ],
            )
        ],
    )


@pytest.mark.parametrize(
    "guidance,runtime_directory",
    [
        ("", "runs"),
        (" Move from reading to editing.", "workspace"),
    ],
)
def test_first_request_probe_ignores_runtime_paths_but_detects_real_prompt_change(
    guidance,
    runtime_directory,
):
    parent = SimpleNamespace(snapshot_id="p", files={PROMPT_BUILDER: b"def _task_execution_prompt():\n return 'a'\n"})
    candidate = SimpleNamespace(
        snapshot_id="c",
        files={PROMPT_BUILDER: b"def _task_execution_prompt():\n return 'b'\n"},
    )
    diff = [SimpleNamespace(path=PROMPT_BUILDER, kind="modified")]
    rollout = report("p", observation("12345678", "abcdefgh", runtime_directory=runtime_directory))
    calls = []

    def run(snapshot, tasks):
        calls.append((snapshot, tasks))
        digest = (
            observation("abcdef12", "87654321", guidance, runtime_directory=runtime_directory)
            if guidance is not None
            else None
        )
        return report(snapshot, digest)

    ctx = SimpleNamespace(inputs={"declared_paths": [PROMPT_BUILDER]}, probe=SimpleNamespace(run=run))
    guard = JiuwenSourcePromptGuard(PROMPT_SOURCE)
    if guidance is None:
        with pytest.raises(InvalidEvaluationResult, match="no trusted system request"):
            guard.check(parent, candidate, diff, rollout, ctx)
    else:
        assert guard.check(parent, candidate, diff, rollout, ctx).accepted is bool(guidance)
    assert calls == [("c", ("train-task",))]


def test_incomplete_probe_distinguishes_failed_grading_from_changed_conditions():
    grader, message = "other", "conditions differ from Train"
    parent = SimpleNamespace(snapshot_id="p", files={PROMPT_BUILDER: b"def _task_execution_prompt(): return 'a'\n"})
    candidate = SimpleNamespace(snapshot_id="c", files={PROMPT_BUILDER: b"def _task_execution_prompt(): return 'b'\n"})
    diff = [SimpleNamespace(path=PROMPT_BUILDER, kind="modified")]
    rollout = report("p", "a" * 64)
    probe = report("c", "b" * 64)
    probe["conditions"]["grader"] = grader
    probe["complete"] = False
    item = probe["items"][0]
    item.update(status="error", score_source="failure", failed_stage="grade")
    item["calls"].pop()
    ctx = FilterContext(call_id="filter", probe=SimpleNamespace(run=lambda *_: probe))

    with pytest.raises(InvalidEvaluationResult, match=message):
        JiuwenSourcePromptGuard(PROMPT_SOURCE).check(parent, candidate, diff, rollout, ctx)


def test_unrelated_change_does_not_dispatch_a_prompt_probe():
    parent = SimpleNamespace(files={"source.py": b"x = 1"})
    candidate = SimpleNamespace(files={"source.py": b"x = 2"})
    diff = [SimpleNamespace(path="source.py", kind="modified")]
    ctx = FilterContext(call_id="filter")
    assert JiuwenSourcePromptGuard(PROMPT_SOURCE).check(parent, candidate, diff, None, ctx).accepted


def test_invalid_manifest_is_rejected_before_identity_prompt_probe():
    paths = [PROMPT_BUILDER, PROMPT_BUILDER]
    parent = SimpleNamespace(files={PROMPT_BUILDER: b"def _task_execution_prompt(): return 'a'\n"})
    candidate = SimpleNamespace(files={PROMPT_BUILDER: b"def _task_execution_prompt(): return 'b'\n"})
    diff = [SimpleNamespace(path=PROMPT_BUILDER, kind="modified")]
    ctx = FilterContext(call_id="filter", inputs={"declared_paths": paths})
    verdict = JiuwenSourcePromptGuard(PROMPT_SOURCE).check(parent, candidate, diff, None, ctx)
    assert not verdict.accepted
    assert "AHE manifest" in verdict.reason
