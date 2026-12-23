# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for shared Train evaluation evidence extraction, S-05 sanitization, and retry handling."""

from __future__ import annotations

import pytest

from corsi.orchestration.operator.shared.evidence import (
    extract_train_item_evidence,
    format_trace_events,
    format_train_report_evidence,
    truncate_head_tail,
)


def test_truncate_head_tail_preserves_question_at_tail():
    text = "Header instruction.\n" + ("context " * 80) + "\nQuestion: What is the exact capital?"
    out = truncate_head_tail(text, 200, label="cut")
    assert "Header instruction." in out
    assert "What is the exact capital?" in out
    assert "...[cut]..." in out


def test_format_trace_events_filters_system_and_transport_noise():
    trace = [
        {"type": "message", "message": {"role": "system", "content": "SECRET_SYS"}},
        {"type": "message", "message": {"role": "user", "content": "USER_PROMPT"}},
        {
            "type": "message",
            "message": {"role": "assistant", "reasoning_content": "Check skill first.", "content": ""},
        },
        {
            "type": "runtime_event",
            "record": {
                "kind": "tool_call",
                "executed_name": "read_skill",
                "args": {"skill": "main"},
                "model_result": "Return concise answer.",
            },
        },
        {"type": "runtime_event", "record": {"kind": "run_end", "stop_reason": "completed", "turns": 2}},
        {"type": "trusted-gateway", "agent_id": "trusted-gateway"},
        {"type": "container_resources", "container_resources": {"memory_mib": 2048}},
    ]
    rendered = format_trace_events(trace, max_chars=2000)
    assert "SECRET_SYS" not in rendered
    assert "USER_PROMPT" not in rendered
    assert "trusted-gateway" not in rendered
    assert "memory_mib" not in rendered
    assert "Check skill first." in rendered
    assert "[tool_call:read_skill]" in rendered
    assert "stop_reason=completed" in rendered


def test_extract_and_format_enforces_s05_sanitization_and_blocks_grade_leaks():
    report = {
        "split": "train",
        "items": [
            {
                "task_id": "nested-1",
                "repetition": 0,
                "status": "graded",
                "failed_stage": "grade",
                "reason": "SECRET_GOLD_ANSWER_IN_REASON",
                "scores": {"correct": 0.0, "f1": 0.5, "tokens": 1200},
                "public_feedback": {
                    "hint": "Keep answer concise.",
                    "execution_artifacts": ["private/path.bin"],
                },
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "answer": "Verbose answer.",
                            "output": {
                                "task_prompt": "Return only the short answer.\nQuestion: Who wrote Hamlet?",
                                "answer": "Verbose answer.",
                                "trace": [
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "tool_call",
                                            "executed_name": "search",
                                            "args": {"q": "Hamlet"},
                                            "model_result": "William Shakespeare",
                                        },
                                    }
                                ],
                            },
                        },
                    },
                    {
                        "stage": "grade",
                        "error": "SECRET_GRADE_ERROR",
                        "failure_facts": {"expected": "SECRET_FAILURE_FACTS"},
                        "result": {
                            "scores": {"correct": 0.0},
                            "feedback": "SECRET_GRADE_FEEDBACK",
                            "details": "SECRET_GRADE_DETAILS",
                            "reason": "SECRET_GRADE_REASON",
                        },
                    },
                ],
            },
            {
                "task_id": "flat-2",
                "repetition": 0,
                "status": "graded",
                "scores": {"correct": 1.0},
                "public_feedback": "All good.",
                "output": "Paris",
                "calls": [],
            },
        ],
    }
    nested = extract_train_item_evidence(report["items"][0])
    assert "Who wrote Hamlet?" in nested["task_prompt"]
    assert nested["answer"] == "Verbose answer."
    assert nested["feedback"] == {"hint": "Keep answer concise."}
    assert "execution_artifacts" not in str(nested["feedback"])
    assert "SECRET_" not in str(nested)

    rendered = format_train_report_evidence(report, metric="correct", max_trace_chars=2000, max_total_chars=8000)
    assert "nested-1" in rendered
    assert "f1=0.5000" in rendered
    assert "[tool_call:search]" in rendered
    assert "Keep answer concise." in rendered
    assert "Grading failed; private grading diagnostics withheld" in rendered
    assert "SECRET_" not in rendered
    assert "execution_artifacts" not in rendered
    assert "flat-2" in rendered
    assert "Paris" in rendered

    with pytest.raises(ValueError, match="split='train'"):
        format_train_report_evidence({"split": "val", "items": []}, metric="correct", max_trace_chars=500, max_total_chars=1000)
    with pytest.raises(ValueError, match="split='train'"):
        format_train_report_evidence({"split": "test", "items": []}, metric="correct", max_trace_chars=500, max_total_chars=1000)


def test_extract_train_item_evidence_prefers_latest_successful_execute_retry():
    item = {
        "task_id": "retry-case",
        "status": "graded",
        "scores": {"correct": 1.0},
        "calls": [
            {
                "stage": "execute",
                "ordinal": 0,
                "error": "transient timeout on attempt 0",
                "failure_facts": {"reason": "stale timeout"},
                "result": {
                    "answer": "STALE_FAILED_ANSWER",
                    "output": {
                        "task_prompt": "Question: 2+2?",
                        "answer": "STALE_FAILED_ANSWER",
                        "trace": "STALE_FAILED_TRACE",
                        "error": "stale error",
                    },
                },
            },
            {
                "stage": "execute",
                "ordinal": 1,
                "error": None,
                "failure_facts": {},
                "result": {
                    "answer": "FINAL_RETRY_ANSWER",
                    "output": {
                        "task_prompt": "Question: 2+2?",
                        "answer": "FINAL_RETRY_ANSWER",
                        "trace": "FINAL_RETRY_TRACE",
                    },
                },
            },
        ],
    }
    ev = extract_train_item_evidence(item)
    assert ev["answer"] == "FINAL_RETRY_ANSWER"
    assert ev["trace"] == "FINAL_RETRY_TRACE"
    assert ev["error"] == ""
    assert "STALE_FAILED" not in str(ev)
