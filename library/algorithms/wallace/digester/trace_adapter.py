# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Adapt Co-RSI archived Train evaluation reports & execution artifacts into Wallace RSI CleanedRuns."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from library.algorithms.wallace.surfaces import HarnessSurfaces

from .cleaner import (
    CleanedRun,
    LogRules,
    RunOutcome,
    Step,
    Wrapper,
    clean_command_output,
    clean_log,
    format_harness_use,
    strip_harness_from_run,
    strip_wrapper,
)


def clean_corsi_episode(
    *,
    task_id: str,
    item: Mapping[str, Any],
    artifacts: Mapping[str, str] | None = None,
    primary_metric: str = "",
    surfaces: HarnessSurfaces | None = None,
    wrapper: Wrapper | None = None,
    log_rules: Sequence[LogRules] = (),
    reference_answer: str = "",
) -> CleanedRun:
    """Convert one Co-RSI Train evaluation item + public execution artifacts into a CleanedRun."""
    artifacts = artifacts or {}
    active_wrapper = Wrapper() if wrapper is None else wrapper
    scores = item.get("scores") if isinstance(item.get("scores"), Mapping) else {}
    score_val = _pick_score(scores, primary_metric)
    resolved: bool | None = None
    is_scored = item.get("status") == "graded" or item.get("score_source") == "failure"
    if is_scored and score_val is not None:
        resolved = float(score_val) >= 1.0
    feedback = item.get("public_feedback") if isinstance(item.get("public_feedback"), Mapping) else {}
    reason = str(feedback.get("reason") or feedback.get("error") or item.get("reason") or "")
    output = str(feedback.get("output") or feedback.get("prediction") or feedback.get("answer") or "")
    method = str(feedback.get("evaluation_method") or feedback.get("judge") or "")
    ref_ans = reference_answer or str(feedback.get("reference_answer") or "")
    failed_f2p = tuple(str(x) for x in (feedback.get("failed_fail_to_pass") or ()))
    failed_p2p = tuple(str(x) for x in (feedback.get("failed_pass_to_pass") or ()))
    failed_tests = (*failed_f2p, *failed_p2p)

    # Reconstruct steps from messages / trace / execution artifacts
    system_prompt, steps, tools_given, tool_steps, skills_opened, skills_pinned = _extract_steps(
        feedback, artifacts, wrapper=active_wrapper, log_rules=log_rules, failed_tests=failed_tests
    )

    raw_test_log = _pick_artifact(artifacts, ("test_output.txt", "test_log", "judge_log", "pytest.log"))
    if not raw_test_log and isinstance(feedback.get("test_output"), str):
        raw_test_log = feedback.get("test_output", "")
    test_log = (
        clean_log(raw_test_log, rules=log_rules, failed_tests=failed_tests, judge_log=True) if raw_test_log else None
    )
    patch = _pick_artifact(artifacts, ("patch.diff", "model_patch.diff", "patch"))
    if not patch and isinstance(feedback.get("patch"), str):
        patch = feedback.get("patch", "")

    skills_given = list(surfaces.names("skill")) if surfaces is not None else []
    harness_use = format_harness_use(
        tools_given=tools_given,
        tool_steps=tool_steps,
        skills_given=skills_given,
        skills_opened=skills_opened,
        skills_pinned=skills_pinned,
    )
    outcome = RunOutcome(
        task_id=task_id,
        resolved=resolved,
        score=score_val,
        reason=reason,
        result_type="answer" if item.get("status") == "graded" else "error",
        output=output,
        tests_reported=bool(failed_tests or feedback.get("passed_fail_to_pass") is not None),
        failed_fail_to_pass=failed_f2p,
        failed_pass_to_pass=failed_p2p,
        passed_fail_to_pass=int(feedback.get("passed_fail_to_pass") or 0),
        passed_pass_to_pass=int(feedback.get("passed_pass_to_pass") or 0),
        execution_error=str(item.get("reason") or "") if item.get("status") != "graded" else "",
        method=method,
        reference_answer=ref_ans,
    )
    cleaned = CleanedRun(
        outcome=outcome,
        source="corsi_evaluation",
        system_prompt=system_prompt,
        steps=tuple(steps),
        test_log=test_log,
        test_log_source="full" if test_log is not None else "",
        patch=patch,
        harness_use=harness_use,
    )
    return strip_harness_from_run(cleaned, surfaces)


def _pick_score(scores: Mapping[str, Any], primary_metric: str) -> float | None:
    if primary_metric and primary_metric in scores:
        val = scores.get(primary_metric)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    for val in scores.values():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _pick_artifact(artifacts: Mapping[str, str], names: Sequence[str]) -> str:
    for name in names:
        if name in artifacts and artifacts.get(name):
            return str(artifacts.get(name))
    for key, value in sorted(artifacts.items()):
        lower = key.lower()
        for name in names:
            if lower.endswith(name) and value:
                return str(value)
    return ""


def _extract_steps(
    feedback: Mapping[str, Any],
    artifacts: Mapping[str, str],
    *,
    wrapper: Wrapper,
    log_rules: Sequence[LogRules],
    failed_tests: Sequence[str],
) -> tuple[str, list[Step], list[str], dict[str, list[str]], dict[str, list[str]], list[str]]:
    system_prompt = ""
    steps: list[Step] = []
    tools_given: list[str] = []
    tool_steps: dict[str, list[str]] = {}
    skills_opened: dict[str, list[str]] = {}
    skills_pinned: list[str] = []

    raw_messages = feedback.get("messages")
    if not isinstance(raw_messages, list):
        raw_trace = _pick_artifact(artifacts, ("messages.json", "trace.json", "trajectory.json"))
        if raw_trace:
            try:
                parsed = json.loads(raw_trace)
                if isinstance(parsed, list):
                    raw_messages = parsed
                elif isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
                    raw_messages = parsed.get("messages")
            except json.JSONDecodeError:
                raw_messages = None

    if isinstance(feedback.get("tools_given"), list):
        tools_given = [str(name) for name in feedback.get("tools_given") or ()]
    if isinstance(feedback.get("skills_pinned"), list):
        skills_pinned = [str(name) for name in feedback.get("skills_pinned") or ()]

    if not isinstance(raw_messages, list):
        prompt_text = str(feedback.get("input") or feedback.get("question") or "")
        if prompt_text:
            stripped, was_cut = strip_wrapper(prompt_text, wrapper)
            note = "wrapper cut" if was_cut else ""
            steps.append(Step(step_id="S001", role="user", text=stripped, note=note))
        reply_text = str(feedback.get("output") or feedback.get("response") or "")
        if reply_text:
            steps.append(Step(step_id=f"S{len(steps) + 1:03d}", role="assistant", text=reply_text))
        return system_prompt, steps, tools_given, tool_steps, skills_opened, skills_pinned

    counter = 0
    call_lookup: dict[str, tuple[str, str]] = {}
    for msg in raw_messages:
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "")
        if role == "system":
            if not system_prompt:
                system_prompt = content
            continue
        counter += 1
        step_id = f"S{counter:03d}"
        if role == "user":
            stripped, was_cut = strip_wrapper(content, wrapper)
            note = "wrapper cut" if was_cut else ""
            steps.append(Step(step_id=step_id, role="user", text=stripped, note=note))
        elif role == "assistant":
            reasoning = str(msg.get("reasoning_content") or "")
            calls = []
            for call in msg.get("tool_calls") or ():
                if isinstance(call, Mapping):
                    fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                    cname = str(call.get("name") or fn.get("name") or "")
                    raw_args = call.get("arguments") or fn.get("arguments")
                    call_id = str(call.get("id") or "")
                    if cname:
                        calls.append(cname)
                        tool_steps.setdefault(cname, []).append(step_id)
                        if call_id:
                            call_lookup[call_id] = (cname, _extract_command_arg(raw_args))
                        if cname in ("skill_tool", "read_skill"):
                            sname = _extract_skill_arg(raw_args)
                            if sname:
                                skills_opened.setdefault(sname, []).append(step_id)
            steps.append(Step(step_id=step_id, role="assistant", text=content, reasoning=reasoning, calls=tuple(calls)))
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            mapped_name, mapped_cmd = call_lookup.get(call_id, ("", ""))
            tname = str(msg.get("name") or msg.get("tool_name") or mapped_name or "tool")
            cmd = str(msg.get("command") or mapped_cmd or "")
            cleaned_out = clean_command_output(cmd, content, rules=log_rules, failed_tests=failed_tests)
            steps.append(Step(step_id=step_id, role="tool", tool=tname, command=cmd, text=cleaned_out, status="ok"))
    return system_prompt, steps, tools_given, tool_steps, skills_opened, skills_pinned


def _extract_command_arg(raw_args: Any) -> str:
    if isinstance(raw_args, Mapping):
        return str(raw_args.get("command") or raw_args.get("cmd") or "")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return str(parsed.get("command") or parsed.get("cmd") or "")
        except json.JSONDecodeError:
            return ""
    return ""


def _extract_skill_arg(raw_args: Any) -> str:
    if isinstance(raw_args, Mapping):
        return str(raw_args.get("name") or raw_args.get("skill") or raw_args.get("skill_name") or "")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return str(parsed.get("name") or parsed.get("skill") or parsed.get("skill_name") or "")
        except json.JSONDecodeError:
            return ""
    return ""
