# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI log cleaner, SWE-bench/runner log rules, and Co-RSI trace adapter."""

from __future__ import annotations

import pytest

from library.algorithms.wallace.digester.benchmarks import LOG_RULES
from library.algorithms.wallace.digester.cleaner import clean_log, find_wrapper, load_log_rules, render_run
from library.algorithms.wallace.digester.trace_adapter import clean_corsi_episode

pytestmark = pytest.mark.unit


def test_swebench_rules_drop_setup_and_passing_while_preserving_failure():
    raw = "\n".join(
        [
            "+ git status",
            "+ pip install -e .",
            "+ : '>>>>> Start Test Output'",
            "+ pytest -rA tests/test_mod.py",
            "=== test session starts ===",
            "platform linux -- Python 3.11",
            "collected 3 items",
            "PASSED tests/test_mod.py::test_one",
            "PASSED tests/test_mod.py::test_two",
            "=== FAILURES ===",
            "____ test_three ____",
            "E   AssertionError: expected 42",
            "=== 1 failed, 2 passed in 0.12s ===",
            "+ : '>>>>> End Test Output'",
            "+ git checkout HEAD tests/",
        ]
    )
    rules = load_log_rules(["library.algorithms.wallace.digester.benchmarks.swebench:LOG_RULES"])
    assert len(rules) == len(LOG_RULES)
    cleaned = clean_log(raw, rules=rules, failed_tests=("tests/test_mod.py::test_three",), judge_log=True)
    assert not cleaned.kept_whole
    assert "setup lines before the test run dropped" in cleaned.text
    assert "passing-test lines dropped" in cleaned.text
    assert "E   AssertionError: expected 42" in cleaned.text
    assert "=== 1 failed, 2 passed in 0.12s ===" in cleaned.text
    assert "lines after the test run dropped" in cleaned.text


def test_wrapper_detection_and_trace_adapter_harness_use():
    wrapper = find_wrapper(
        [
            "RULE: Reply with an integer only.\nSolve 2+2.\nEND.",
            "RULE: Reply with an integer only.\nSolve 3+5.\nEND.",
        ]
    )
    assert wrapper.prefix == ("RULE: Reply with an integer only.",)
    assert wrapper.suffix == ("END.",)

    item = dict(
        task_id="math-1",
        status="graded",
        scores={"accuracy": 0.0},
        public_feedback=dict(
            reason="wrong answer",
            output="5",
            evaluation_method="exact_match",
            tools_given=["calc", "bash"],
            messages=[
                {"role": "system", "content": "You are a solver."},
                {"role": "user", "content": "RULE: Reply with an integer only.\nSolve 2+2.\nEND."},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "Let me add.",
                    "tool_calls": [{"id": "c1", "name": "calc", "arguments": "{}"}],
                },
                {"role": "tool", "name": "calc", "content": "5"},
                {"role": "assistant", "content": "5"},
            ],
        ),
    )
    cleaned = clean_corsi_episode(
        task_id="math-1",
        item=item,
        primary_metric="accuracy",
        wrapper=wrapper,
        reference_answer="4",
    )
    rendered = render_run(cleaned)
    assert "# Episode" in rendered
    assert "Outcome: not resolved" in rendered
    assert "Reference answer: 4" in rendered
    assert "Tools given: calc, bash" in rendered
    assert "never called: bash" in rendered
    assert "task wrapper cut" in rendered


def test_trace_adapter_extracts_liteagent_calls_trajectory_shell_status_and_skills():
    from library.algorithms.wallace.surfaces import HarnessSurfaces, PromptSectionItem, SkillItem

    surfaces = HarnessSurfaces(
        layout="liteagent",
        prompt_sections=(PromptSectionItem(name="system", text="Base system prompt.", file="prompts/system.md"),),
        skills=(
            SkillItem(
                name="triage",
                description="Triage failures",
                body="Always check pytest tracebacks first.",
                directory="skills/triage",
                files={
                    "SKILL.md": "---\nname: triage\ndescription: Triage failures\n---\n\nAlways check pytest tracebacks first.\n"
                },
            ),
        ),
    )
    item = {
        "task_id": "swe-1",
        "status": "graded",
        "scores": {"resolved": 0},
        "calls": [
            {
                "stage": "execute",
                "status": "completed",
                "result": {
                    "output": {
                        "task_prompt": "Fix bug in foo.py",
                        "answer": "Done.",
                        "model_patch": "diff --git a/foo.py b/foo.py\n--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-x=1\n+x=2\n",
                        "trace": [
                            {"type": "message", "message": {"role": "system", "content": "Base system prompt."}},
                            {"type": "message", "message": {"role": "user", "content": "Fix bug in foo.py"}},
                            {
                                "type": "message",
                                "message": {
                                    "role": "assistant",
                                    "content": "Checking skill and grepping.",
                                    "reasoning_content": "Let's read triage skill.",
                                    "tool_calls": [
                                        {"id": "c1", "name": "read_skill", "arguments": '{"name": "triage"}'},
                                        {"id": "c2", "name": "bash", "arguments": '{"command": "grep needle foo.py"}'},
                                        {
                                            "id": "c3",
                                            "name": "bash",
                                            "arguments": '{"command": "pytest tests/test_foo.py"}',
                                        },
                                        {"id": "c4", "name": "edit_file", "arguments": '{"path": "foo.py"}'},
                                    ],
                                },
                            },
                            {
                                "type": "message",
                                "message": {
                                    "role": "tool",
                                    "tool_call_id": "c1",
                                    "name": "read_skill",
                                    "content": "Always check pytest tracebacks first.",
                                },
                            },
                            {
                                "type": "message",
                                "message": {
                                    "role": "tool",
                                    "tool_call_id": "c2",
                                    "name": "bash",
                                    "content": '{"exit_code": 1, "timed_out": false, "truncated": false, "output": ""}',
                                },
                            },
                            {
                                "type": "message",
                                "message": {
                                    "role": "tool",
                                    "tool_call_id": "c3",
                                    "name": "bash",
                                    "content": '{"exit_code": 1, "timed_out": false, "truncated": false, "output": "FAILED tests/test_foo.py::test_a"}',
                                },
                            },
                            {
                                "type": "message",
                                "message": {
                                    "role": "tool",
                                    "tool_call_id": "c4",
                                    "name": "edit_file",
                                    "content": "Tool edit_file error: file not found",
                                },
                            },
                            {"type": "message", "message": {"role": "assistant", "content": "Done."}},
                        ],
                    }
                },
            }
        ],
    }

    cleaned = clean_corsi_episode(
        task_id="swe-1",
        item=item,
        primary_metric="resolved",
        surfaces=surfaces,
    )
    assert cleaned.patch and "foo.py" in cleaned.patch
    assert cleaned.outcome.changed_files == ("foo.py",)
    # Opened skill text was stripped and recorded in harness_use.
    assert any("Skills given: triage" in line for line in cleaned.harness_use)
    assert any("Skill use:" in line and "triage" in line for line in cleaned.harness_use)
    tool_steps = [s for s in cleaned.steps if s.role == "tool"]
    assert len(tool_steps) == 4
    assert 'the skill file "triage" is left out' in tool_steps[0].text
    assert tool_steps[1].status == "benign"  # grep exit 1 is benign
    assert tool_steps[2].status == "failed"  # pytest exit 1 is failure
    assert tool_steps[3].status == "failed"  # "Tool edit_file error:"
    rendered = render_run(cleaned)
    assert "Failed commands:" in rendered
    assert "Non-zero exits that are not failures:" in rendered
    assert "Changed files: foo.py" in rendered
