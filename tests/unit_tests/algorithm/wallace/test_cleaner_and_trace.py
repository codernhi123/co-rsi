# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI log cleaner, custom log rules, and Co-RSI trace adapter."""

from __future__ import annotations

import pytest

from corsi.algorithm.wallace.digester.cleaner import RunOutcome, clean_log, find_wrapper, load_log_rules, render_run
from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

pytestmark = pytest.mark.unit


class _DummyRunnerRules:
    name = "dummy"

    def applies(self, lines):
        return any("DUMMY_START" in line for line in lines)

    def test_run(self, lines):
        start = next((i for i, line in enumerate(lines) if "DUMMY_START" in line), None)
        end = next((i for i, line in enumerate(lines) if "DUMMY_END" in line), None)
        return (start, end + 1) if start is not None and end is not None else None

    def reports(self, lines):
        return ()

    def noise(self, lines):
        return ["passing-test lines" if line.startswith("PASSED ") else "" for line in lines]

    def important(self, line):
        return "AssertionError" in line or "FAILED" in line


DUMMY_LOG_RULES = (_DummyRunnerRules(),)


def test_custom_log_rules_and_benchmark_agnostic_outcome_rendering():
    raw = "\n".join(
        [
            "setup line 1",
            "setup line 2",
            "DUMMY_START",
            "PASSED tests/test_mod.py::test_one",
            "PASSED tests/test_mod.py::test_two",
            "FAILED tests/test_mod.py::test_three",
            "AssertionError: expected 42",
            "DUMMY_END",
            "teardown line 1",
            "teardown line 2",
        ]
    )
    rules = load_log_rules([f"{__name__}:DUMMY_LOG_RULES"])
    assert len(rules) == 1
    cleaned = clean_log(raw, rules=rules, failed_tests=("tests/test_mod.py::test_three",), judge_log=True)
    assert not cleaned.kept_whole
    assert "setup lines before the test run dropped" in cleaned.text
    assert "passing-test lines dropped" in cleaned.text
    assert "AssertionError: expected 42" in cleaned.text
    assert "lines after the test run dropped" in cleaned.text

    # Non-coding tasks (e.g., SearchQA) omit Tests/Patch/Changed files lines completely.
    qa_item = dict(
        task_id="qa-1",
        status="graded",
        scores={"exact_match": 0.0},
        public_feedback=dict(reason="wrong answer", output="Paris", evaluation_method="exact_match"),
    )
    qa_rendered = render_run(clean_corsi_episode(task_id="qa-1", item=qa_item, primary_metric="exact_match"))
    assert "Tests:" not in qa_rendered
    assert "Patch:" not in qa_rendered
    assert "Changed files:" not in qa_rendered

    # Tasks that report failed_tests render them generically.
    coding_item = dict(
        task_id="code-1",
        status="graded",
        scores={"resolved": 0.0},
        public_feedback=dict(failed_tests=["tests/test_mod.py::test_three"], patch_applied=True),
    )
    coding_rendered = render_run(clean_corsi_episode(task_id="code-1", item=coding_item, primary_metric="resolved"))
    assert "Failed tests (1):" in coding_rendered
    assert "- tests/test_mod.py::test_three" in coding_rendered
    assert "Patch: applied" in coding_rendered

    # RunOutcome defaults leave optional coding fields empty.
    bare = RunOutcome(task_id="x", resolved=False, score=0.0, reason="", result_type="answer")
    assert bare.failed_tests == () and bare.patch_status == "" and bare.changed_files == ()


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
    from corsi.algorithm.wallace.surfaces import HarnessSurfaces, PromptSectionItem, SkillItem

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


def test_trace_adapter_reference_answers_and_recovered_runtime_events() -> None:
    from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

    # 1. public_feedback["reference_answers"] (list or str) flows into RunOutcome.reference_answer.
    item_list_ref = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {"reference_answers": ["Paris", "City of Light"]},
        "calls": [
            {
                "stage": "execute",
                "result": {"output": {"task_prompt": "Capital of France?", "answer": "Lyon", "trace": []}},
            }
        ],
    }
    cleaned_ref = clean_corsi_episode(task_id="q1", item=item_list_ref, primary_metric="correct")
    assert cleaned_ref.outcome.reference_answer == '["Paris", "City of Light"]'

    item_str_ref = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {"reference_answers": "42"},
        "calls": [{"stage": "execute", "result": {"output": {"answer": "41", "trace": []}}}],
    }
    cleaned_str = clean_corsi_episode(task_id="q2", item=item_str_ref, primary_metric="correct")
    assert cleaned_str.outcome.reference_answer == "42"

    # 2. Recovered runtime_event-only trace builds steps, filters delegation_id, and reads run_end metadata.
    item_recovered = {
        "status": "error",
        "reason": "timeout",
        "scores": {},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "task_prompt": "Fix bug",
                        "failure_kind": "transient",
                        "error": "worker timed out",
                        "trace": [
                            {"type": "message", "message": {"role": "user", "content": "Fix bug", "recovered": True}},
                            {
                                "type": "runtime_event",
                                "record": {
                                    "kind": "tool_call",
                                    "tool": "shell",
                                    "args": {"command": "pytest -q"},
                                    "post_rail_result": '{"exit_code": 1, "output": "FAILED test_x"}',
                                },
                            },
                            {
                                "type": "runtime_event",
                                "record": {
                                    "kind": "tool_call",
                                    "delegation_id": "sub-1",
                                    "tool": "hidden_sub_tool",
                                    "args": {"command": "echo ignore"},
                                    "result": "ok",
                                },
                            },
                            {
                                "type": "runtime_event",
                                "record": {"kind": "run_end", "stop_reason": "max_turns", "turns": 10},
                            },
                        ],
                    }
                },
            }
        ],
    }
    cleaned_rec = clean_corsi_episode(task_id="q3", item=item_recovered, primary_metric="correct")
    assert cleaned_rec.outcome.termination_reason == "max_turns"
    assert cleaned_rec.outcome.iterations_used == 10
    assert cleaned_rec.outcome.execution_error == "transient: worker timed out"
    tool_steps = [s for s in cleaned_rec.steps if s.role == "tool"]
    assert len(tool_steps) == 1
    assert tool_steps[0].command == "pytest -q"
    assert tool_steps[0].status == "failed"


def test_trace_adapter_liteagent_searchqa_redaction_and_retry_order(monkeypatch):
    from corsi.algorithm.wallace.digester.assemble import build_digest, number_record, parse_reply
    from corsi.algorithm.wallace.digester.trace_adapter import extract_task_prompt
    from corsi.algorithm.wallace.surfaces import HarnessSurfaces, PromptSectionItem, SkillItem

    monkeypatch.setenv("OPENAI_API_KEY", "sk-wallace-secret-12345")
    topics = (
        "entity",
        "alias",
        "timeframe",
        "location",
        "unit",
        "currency",
        "title",
        "acronym",
        "spelling",
        "punctuation",
        "quote",
        "parenthetical",
        "article",
        "plural",
        "tense",
        "number",
        "date",
        "century",
        "author",
        "inventor",
        "company",
        "country",
        "state",
        "river",
        "mountain",
        "treaty",
        "award",
        "film",
        "album",
        "song",
    )
    long_skill_body = "\n".join(
        f"Check the {topic} carefully against every supplied passage before answering concisely." for topic in topics
    )
    long_tool_output = "\n".join(
        f"passage about {topic}: historical notes regarding Boeing aerospace engineering division" for topic in topics
    )
    wrapper = find_wrapper(
        [
            "Answer concisely.\n\nContext:\nDoc A\nQuestion:\nQ1?",
            "Answer concisely.\n\nContext:\nDoc B\nQuestion:\nQ2?",
        ]
    )
    item = {
        "task_id": "sqa-1",
        "status": "graded",
        "scores": {"correct": 0.0, "f1": 0.11},
        "public_feedback": None,
        "calls": [
            {
                "stage": "execute",
                "result": {"output": {"task_prompt": "stale attempt", "answer": "stale"}},
            },
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "task_prompt": "Answer concisely.\n\nContext:\nDoc A (sk-wallace-secret-12345)\nQuestion:\nQ1?",
                        "answer": "**Boeing** via Authorization: Bearer tok-999",
                        "model_patch": "https://user:pass123@example.com/repo",
                        "trace": [
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {"role": "system", "content": "Be concise."},
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {
                                    "role": "user",
                                    "content": "Answer concisely.\n\nContext:\nDoc A (sk-wallace-secret-12345)\nQuestion:\nQ1?",
                                },
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "reasoning_content": "Opening main skill (secret sk-wallace-secret-12345).",
                                    "tool_calls": [
                                        {
                                            "id": "call-1",
                                            "type": "function",
                                            "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                                        }
                                    ],
                                },
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {"role": "tool", "tool_call_id": "call-1", "content": long_skill_body},
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call-2",
                                            "type": "function",
                                            "function": {"name": "search_docs", "arguments": '{"query":"Boeing"}'},
                                        }
                                    ],
                                },
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {"role": "tool", "tool_call_id": "call-2", "content": long_tool_output},
                            },
                            {
                                "type": "message",
                                "agent_id": "liteagent",
                                "message": {
                                    "role": "assistant",
                                    "content": "**Boeing** via Authorization: Bearer tok-999",
                                },
                            },
                            {"type": "runtime_event", "record": {"kind": "run_end"}},
                        ],
                    }
                },
            },
        ],
    }

    assert "sk-wallace-secret-12345" not in extract_task_prompt(item)
    surfaces = HarnessSurfaces(
        layout="liteagent",
        prompt_sections=(PromptSectionItem(name="system", priority=10, text="Be concise.", file="prompts/system.md"),),
        skills=(
            SkillItem(
                name="main",
                description="Main skill",
                body=long_skill_body,
                directory="skills/main",
                files={"SKILL.md": long_skill_body},
            ),
        ),
    )
    cleaned = clean_corsi_episode(
        task_id="sqa-1",
        item=item,
        primary_metric="correct",
        surfaces=surfaces,
        wrapper=wrapper,
    )
    record = number_record(cleaned)
    assert record.count > 20
    digest = build_digest(
        record,
        parse_reply(
            '{"cuts": [{"lines": "L0001-L0025", "what": "search hits"}], '
            '"actions": {"S003": "opened main skill", "S005": "searched docs"}}'
        ),
    )
    assert "sk-wallace-secret-12345" not in digest
    assert "tok-999" not in digest
    assert "pass123" not in digest
    assert "[REDACTED]" in digest
    assert "stale attempt" not in digest
    assert "Skill use: main: opened by the agent at S002" in digest
    assert 'the prompt section "system" is left out' in digest
    assert "⟦Task · S001" in digest
    assert "task wrapper cut" in digest
    assert "Opening main skill" in digest
    assert "read_skill: opened main skill" in digest
    assert 'the skill file "main" is left out' in digest
    assert "search_docs: searched docs" in digest
    assert "⟦cut:" in digest

    # Plain string execute output falls back cleanly to Final answer.
    str_item = {
        "status": "graded",
        "scores": {"correct": 0.0},
        "calls": [{"stage": "execute", "result": {"output": "raw string reply with sk-wallace-secret-12345"}}],
    }
    str_cleaned = clean_corsi_episode(task_id="sqa-2", item=str_item, primary_metric="correct")
    assert "[REDACTED]" in str_cleaned.outcome.output
    assert "sk-wallace-secret-12345" not in str_cleaned.outcome.output


def test_format_harness_use_distinguishes_none_from_empty_and_gates_never_called() -> None:
    from corsi.algorithm.wallace.digester.cleaner import format_harness_use

    # None -> not recorded; no calls -> omits "never called".
    unknown = format_harness_use(
        tools_given=None,
        tool_steps={},
        skills_given=None,
        skills_opened={},
    )
    assert "Tools given: not recorded" in unknown
    assert "Tool calls: none" in unknown
    assert all("Skills given" not in line for line in unknown)
    assert all("never called" not in line for line in unknown)

    # Empty lists -> explicitly "none", not "not recorded"; no calls -> omits "never called".
    explicit_empty = format_harness_use(
        tools_given=[],
        tool_steps={},
        skills_given=[],
        skills_opened={},
    )
    assert "Tools given: none" in explicit_empty
    assert "Skills given: none" in explicit_empty
    assert all("Skill use:" not in line for line in explicit_empty)

    # Given tools with zero calls -> does NOT append "; never called: ...".
    no_calls = format_harness_use(
        tools_given=["calc", "bash"],
        tool_steps={},
        skills_given=[],
        skills_opened={},
    )
    assert "Tool calls: none" in no_calls
    assert all("never called" not in line for line in no_calls)

    # Given tools with at least one call -> DOES append "; never called: ...".
    partial_calls = format_harness_use(
        tools_given=["calc", "bash"],
        tool_steps={"calc": ["S002"]},
        skills_given=["triage"],
        skills_opened={},
    )
    assert "Tool calls: calc ×1 (S002); never called: bash" in partial_calls
    assert "Skills given: triage" in partial_calls
    assert "Skill use: triage: not pinned, and never opened by the agent" in partial_calls


def test_trace_adapter_redacts_public_feedback_and_parses_acp_events() -> None:
    secret = "sk-SUPERSECRET1234567890abcdef"
    item = {
        "task_id": "t1",
        "status": "graded",
        "scores": {"acc": 0.0},
        "public_feedback": {
            "test_output": f"token {secret} leaked in test_log",
            "reason": f"failed with {secret}",
            "messages": [{"role": "user", "content": f"prompt with {secret}"}],
        },
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "answer": "done",
                        "events": [
                            {
                                "kind": "thought",
                                "payload": {"content": {"type": "text", "text": f"think {secret}"}},
                            },
                            {
                                "kind": "tool_call",
                                "payload": {"title": "bash", "rawInput": {"cmd": "ls"}},
                            },
                            {
                                "kind": "tool_result",
                                "payload": {
                                    "name": "bash",
                                    "rawOutput": f"a.py {secret}",
                                    "status": "failed",
                                },
                            },
                            {
                                "kind": "message",
                                "payload": {"content": {"type": "text", "text": "done"}},
                            },
                        ],
                    }
                },
            }
        ],
    }
    cleaned = clean_corsi_episode(task_id="t1", item=item, primary_metric="acc")
    assert cleaned.test_log is not None
    assert secret not in cleaned.test_log.text
    assert secret not in cleaned.outcome.reason
    for step in cleaned.steps:
        assert secret not in step.text
        assert secret not in step.reasoning
    assert [(s.role, s.tool, s.text, s.reasoning, s.exit_code) for s in cleaned.steps] == [
        ("user", "", "prompt with [REDACTED]", "", None),
        ("assistant", "", "", "think [REDACTED]", None),
        ("tool", "bash", "", "", None),
        ("tool", "bash", "a.py [REDACTED]", "", 1),
        ("assistant", "", "done", "", None),
    ]
