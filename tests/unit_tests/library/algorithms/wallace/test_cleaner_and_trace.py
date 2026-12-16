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
    assert "Reference answer: 4" in rendered
    assert "Tools given: calc, bash" in rendered
    assert "never called: bash" in rendered
    assert "task wrapper cut" in rendered
