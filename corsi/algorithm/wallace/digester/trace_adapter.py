# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Adapt Co-RSI Train evaluation items (``item["calls"]`` + ``public_feedback``) into Wallace RSI CleanedRuns."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from corsi.algorithm.wallace.measurement import is_settled_failure_item
from corsi.algorithm.wallace.surfaces import HarnessSurfaces
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

from .cleaner import (
    CleanedRun,
    LogRules,
    RunOutcome,
    Step,
    Wrapper,
    clean_command_output,
    clean_log,
    exit_status,
    format_harness_use,
    strip_harness_from_run,
    strip_wrapper,
)

_DIFF_TARGET = re.compile(r"^\+\+\+ (?:b/)?(.+)$", re.M)
_TOOL_ERROR = re.compile(r"^Tool \S+ error:")
_PLATFORM_FAILURE_KINDS = frozenset({"configuration", "transient"})
_STEP_LIMIT_REASONS = frozenset(
    {"max_turns", "max_turns_reached", "step_limit", "max_steps", "max_iterations", "iteration_limit"}
)
_BARE_API_KEY = re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_-]{12,}\b")


@dataclass(frozen=True, slots=True)
class _ExtractedSteps:
    system_prompt: str
    steps: list[Step]
    tools_given: list[str] | None
    tool_steps: dict[str, list[str]]
    skills_opened: dict[str, list[str]]
    skills_pinned: list[str]
    iterations_used: int | None
    stop_reason: str


def _extract_reference_answer(feedback: Mapping[str, Any]) -> str:
    answers = feedback.get("reference_answers")
    if isinstance(answers, str):
        return answers
    if isinstance(answers, list) and answers and all(isinstance(ans, str) for ans in answers):
        return json.dumps(answers, ensure_ascii=False)
    return str(feedback.get("reference_answer") or "")


def _redact_str(value: Any, secrets: tuple[str, ...]) -> str:
    text = str(value or "")
    if not text:
        return ""
    return _BARE_API_KEY.sub("[REDACTED]", redact_text(text, secrets))


def _redact_value(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _redact_str(value, secrets)
    if isinstance(value, Mapping):
        return {key: _redact_value(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, secrets) for item in value)
    return value


def extract_task_prompt(item: Mapping[str, Any]) -> str:
    """Extract the raw task prompt from a Co-RSI Train evaluation item for shared wrapper detection."""
    exec_out = _execute_output(item)
    if isinstance(exec_out, Mapping):
        prompt = exec_out.get("task_prompt")
        if isinstance(prompt, str) and prompt.strip():
            return prompt
        raw_exec_msgs = exec_out.get("messages")
        if isinstance(raw_exec_msgs, list):
            for msg in raw_exec_msgs:
                if isinstance(msg, Mapping) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    if msg.get("content", "").strip():
                        return str(msg.get("content"))
        trace = exec_out.get("trace")
        if isinstance(trace, list):
            for entry in trace:
                if isinstance(entry, Mapping) and entry.get("type") == "message":
                    msg = entry.get("message")
                    if isinstance(msg, Mapping) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
                        if msg.get("content", "").strip():
                            return str(msg.get("content"))
    secrets = secrets_from()
    feedback = item.get("public_feedback") if isinstance(item.get("public_feedback"), Mapping) else {}
    raw_messages = feedback.get("messages")
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if isinstance(msg, Mapping) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
                if msg.get("content", "").strip():
                    return _redact_str(msg.get("content"), secrets)
    raw = str(feedback.get("input") or feedback.get("question") or "")
    return _redact_str(raw, secrets) if raw else ""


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
    conditions: Mapping[str, Any] | None = None,
) -> CleanedRun:
    """Convert one Co-RSI Train evaluation item (with ``calls`` / ``public_feedback``) into a CleanedRun."""
    secrets = secrets_from()
    artifacts = _redact_value(dict(artifacts or {}), secrets)
    reference_answer = _redact_str(reference_answer, secrets) if reference_answer else ""
    active_wrapper = Wrapper() if wrapper is None else wrapper
    scores = item.get("scores") if isinstance(item.get("scores"), Mapping) else {}
    score_val = _pick_score(scores, primary_metric)
    resolved: bool | None = None
    is_scored = item.get("status") == "graded" or is_settled_failure_item(conditions, item)
    if is_scored and score_val is not None:
        resolved = float(score_val) >= 1.0

    exec_out = _execute_output(item)
    raw_feedback = item.get("public_feedback") if isinstance(item.get("public_feedback"), Mapping) else {}
    feedback = _redact_value(dict(raw_feedback), secrets)
    item_reason_safe = _redact_str(item.get("reason"), secrets)
    reason = str(
        feedback.get("reason")
        or feedback.get("error")
        or (exec_out.get("error") if isinstance(exec_out, Mapping) else "")
        or item_reason_safe
        or ""
    )
    output = str(
        (exec_out.get("answer") if isinstance(exec_out, Mapping) else "")
        or feedback.get("output")
        or feedback.get("prediction")
        or feedback.get("answer")
        or ""
    )
    method = str(feedback.get("evaluation_method") or feedback.get("judge") or "")
    ref_ans = reference_answer or _extract_reference_answer(feedback)
    raw_failed: list[str] = []
    for key in ("failed_tests", "failed_fail_to_pass", "failed_pass_to_pass"):
        vals = feedback.get(key)
        if isinstance(vals, (list, tuple)):
            raw_failed.extend(str(x) for x in vals if str(x).strip())
    failed_tests = tuple(dict.fromkeys(raw_failed))

    extracted = _extract_steps(
        exec_out,
        feedback,
        artifacts,
        wrapper=active_wrapper,
        log_rules=log_rules,
        failed_tests=failed_tests,
    )
    system_prompt = extracted.system_prompt
    steps = extracted.steps
    tools_given = extracted.tools_given
    tool_steps = extracted.tool_steps
    skills_opened = extracted.skills_opened
    skills_pinned = extracted.skills_pinned
    iterations_used = extracted.iterations_used
    stop_reason = extracted.stop_reason

    raw_test_log = _pick_artifact(artifacts, ("test_output.txt", "test_log", "judge_log", "pytest.log"))
    if not raw_test_log and isinstance(feedback.get("test_output"), str):
        raw_test_log = feedback.get("test_output", "")
    test_log = (
        clean_log(raw_test_log, rules=log_rules, failed_tests=failed_tests, judge_log=True) if raw_test_log else None
    )
    patch = ""
    if isinstance(exec_out, Mapping) and isinstance(exec_out.get("model_patch"), str):
        patch = str(exec_out.get("model_patch") or "")
    if not patch:
        patch = _pick_artifact(artifacts, ("patch.diff", "model_patch.diff", "patch"))
    if not patch and isinstance(feedback.get("patch"), str):
        patch = feedback.get("patch", "")
    changed_files = _changed_files_from_patch(patch)
    patch_applied = feedback.get("patch_applied") if isinstance(feedback.get("patch_applied"), bool) else None
    has_patch_field = bool(patch) or (isinstance(exec_out, Mapping) and "model_patch" in exec_out)
    if has_patch_field and not patch.strip():
        patch_status = "empty"
    elif isinstance(patch_applied, bool):
        patch_status = "applied" if patch_applied else "did not apply"
    elif patch.strip():
        patch_status = "present"
    else:
        patch_status = ""

    if tools_given is None and surfaces is not None:
        tools_given = list(surfaces.names("tool"))
    skills_given: list[str] | None = list(surfaces.names("skill")) if surfaces is not None else None
    harness_use = format_harness_use(
        tools_given=tools_given,
        tool_steps=tool_steps,
        skills_given=skills_given,
        skills_opened=skills_opened,
        skills_pinned=skills_pinned,
    )

    raw_exec_err = str(
        (exec_out.get("error") if isinstance(exec_out, Mapping) else "")
        or (item_reason_safe if item.get("status") != "graded" else "")
        or ""
    )
    failure_kind = str(exec_out.get("failure_kind") or "") if isinstance(exec_out, Mapping) else ""
    if item.get("failed_stage") == "grade":
        exec_error = f"grading failed: {item_reason_safe}" if item_reason_safe else "grading failed"
    elif failure_kind in _PLATFORM_FAILURE_KINDS:
        exec_error = f"{failure_kind}: {raw_exec_err}" if raw_exec_err else failure_kind
    else:
        exec_error = raw_exec_err
    termination_reason = stop_reason if (stop_reason and stop_reason != "completed") else ""
    hit_step_limit = termination_reason.strip().lower() in _STEP_LIMIT_REASONS
    result_type = "answer" if (output.strip() or item.get("status") == "graded") and not raw_exec_err else "error"
    outcome = RunOutcome(
        task_id=task_id,
        resolved=resolved,
        score=score_val,
        reason=reason,
        result_type=result_type,
        termination_reason=termination_reason,
        hit_step_limit=hit_step_limit,
        iterations_used=iterations_used,
        output=output,
        failed_tests=failed_tests,
        patch_status=patch_status,
        changed_files=changed_files,
        execution_error=exec_error,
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


def _execute_output(item: Mapping[str, Any]) -> Mapping[str, Any] | None:
    calls = item.get("calls")
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        return None
    secrets = secrets_from()
    for call in reversed(calls):
        if not isinstance(call, Mapping) or call.get("stage") != "execute":
            continue
        result = call.get("result")
        if not isinstance(result, Mapping):
            result = call.get("failure_facts")
        if not isinstance(result, Mapping):
            if call.get("error"):
                return _redact_value({"error": call.get("error")}, secrets)
            continue
        output = result.get("output")
        payload: dict[str, Any] = {}
        if isinstance(output, Mapping):
            payload = dict(output)
            if call.get("error") and not payload.get("error"):
                payload["error"] = call.get("error")
        elif isinstance(output, str) and output.strip():
            payload = {"answer": output}
            if call.get("error"):
                payload["error"] = call.get("error")
        elif call.get("error"):
            payload = {"error": call.get("error")}
        elif "output" not in result:
            payload = dict(result)
        if payload:
            return _redact_value(payload, secrets)
    return None


def _changed_files_from_patch(patch: str) -> tuple[str, ...]:
    if not patch:
        return ()
    found: list[str] = []
    for match in _DIFF_TARGET.findall(patch):
        cleaned = match.strip().split("\t", 1)[0]
        if cleaned and cleaned != "/dev/null" and cleaned not in found:
            found.append(cleaned)
    return tuple(found)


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


def _parse_trace_messages_and_events(
    exec_out: Mapping[str, Any] | None,
    feedback: Mapping[str, Any],
    artifacts: Mapping[str, str],
) -> tuple[list[Mapping[str, Any]] | None, list[Mapping[str, Any]], dict[str, Mapping[str, Any]], int | None, str]:
    raw_messages: list[Mapping[str, Any]] | None = None
    own_events: list[Mapping[str, Any]] = []
    tool_events: dict[str, Mapping[str, Any]] = {}
    model_turns = 0
    stop_reason = ""
    run_end_turns: int | None = None

    if isinstance(exec_out, Mapping) and isinstance(exec_out.get("messages"), list) and exec_out.get("messages"):
        raw_messages = list(exec_out.get("messages") or ())
    if isinstance(exec_out, Mapping) and exec_out.get("stop_reason"):
        stop_reason = str(exec_out.get("stop_reason") or stop_reason)

    if isinstance(exec_out, Mapping) and isinstance(exec_out.get("trace"), list):
        msgs: list[Mapping[str, Any]] = []
        for entry in exec_out.get("trace") or ():
            if not isinstance(entry, Mapping):
                continue
            kind = entry.get("type")
            if kind == "message" and isinstance(entry.get("message"), Mapping):
                msgs.append(entry.get("message"))
            elif kind == "message" and entry.get("role"):
                msgs.append(entry)
            elif kind == "runtime_event" and isinstance(entry.get("record"), Mapping):
                rec = entry.get("record")
                if rec.get("delegation_id"):
                    continue
                own_events.append(rec)
                ev_kind = rec.get("event") or rec.get("kind")
                if ev_kind == "tool_call":
                    call_id = str(rec.get("tool_call_id") or "")
                    if call_id:
                        tool_events[call_id] = rec
                elif ev_kind == "model_turn":
                    model_turns += 1
                elif ev_kind == "run_end":
                    stop_reason = str(rec.get("stop_reason") or stop_reason)
                    turns_val = rec.get("turns")
                    if isinstance(turns_val, int) and not isinstance(turns_val, bool):
                        run_end_turns = turns_val
        if raw_messages is None and msgs:
            raw_messages = msgs

    if isinstance(exec_out, Mapping) and isinstance(exec_out.get("events"), list):
        prev_ev_kind = ""
        for rec in exec_out.get("events") or ():
            if not isinstance(rec, Mapping) or rec.get("delegation_id"):
                continue
            own_events.append(rec)
            merged_rec = _merge_event_record(rec)
            ev_kind = merged_rec.get("event") or merged_rec.get("kind") or merged_rec.get("type")
            session_update = str(merged_rec.get("sessionUpdate") or "")
            if ev_kind == "tool_call":
                call_id = str(
                    merged_rec.get("tool_call_id") or merged_rec.get("toolCallId") or merged_rec.get("id") or ""
                )
                if call_id:
                    tool_events[call_id] = merged_rec
            elif ev_kind == "model_turn":
                model_turns += 1
            elif ev_kind in ("assistant", "message") or session_update == "agent_message_chunk":
                is_chunk = session_update == "agent_message_chunk"
                if not is_chunk or prev_ev_kind != "agent_message_chunk":
                    model_turns += 1
                ev_kind = "agent_message_chunk" if is_chunk else str(ev_kind)
            elif ev_kind == "run_end":
                stop_reason = str(merged_rec.get("stop_reason") or stop_reason)
                turns_val = merged_rec.get("turns")
                if isinstance(turns_val, int) and not isinstance(turns_val, bool):
                    run_end_turns = turns_val
            prev_ev_kind = str(ev_kind or "")

    if raw_messages is None and isinstance(feedback.get("messages"), list):
        raw_messages = feedback.get("messages")

    if raw_messages is None:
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

    iterations = run_end_turns if run_end_turns is not None else (model_turns or None)
    return raw_messages, own_events, tool_events, iterations, stop_reason


def _merge_event_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Unpack nested ACP ``payload`` dicts while preserving top-level event metadata."""
    payload = rec.get("payload")
    merged = dict(payload) if isinstance(payload, Mapping) else {}
    for key, value in rec.items():
        if key != "payload":
            merged[key] = value
    return merged


def _extract_acp_text(value: Any) -> str:
    """Extract displayable text from plain strings, ACP content dicts, or content-block lists."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        if "text" in value and isinstance(value["text"], str):
            return value["text"]
        if "content" in value:
            return _extract_acp_text(value["content"])
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        parts = [_extract_acp_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    return str(value)


def _extract_event_steps(
    events: Sequence[Mapping[str, Any]],
    *,
    exec_out: Mapping[str, Any] | None,
    feedback: Mapping[str, Any],
    wrapper: Wrapper,
    log_rules: Sequence[LogRules],
    failed_tests: Sequence[str],
    tool_steps: dict[str, list[str]],
    skills_opened: dict[str, list[str]],
) -> list[Step]:
    steps: list[Step] = []
    prompt_text = str(
        (exec_out.get("task_prompt") if isinstance(exec_out, Mapping) else "")
        or feedback.get("input")
        or feedback.get("question")
        or ""
    )
    if not prompt_text and isinstance(feedback.get("messages"), list):
        for msg in feedback.get("messages") or ():
            if isinstance(msg, Mapping) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
                if msg.get("content", "").strip():
                    prompt_text = str(msg.get("content"))
                    break
    if prompt_text:
        stripped, was_cut = strip_wrapper(prompt_text, wrapper)
        note = "wrapper cut" if was_cut else ""
        steps.append(Step(step_id="S001", role="user", text=stripped, note=note))

    pending_tool_calls: list[tuple[str, str, Any, dict[str, Any]]] = []

    def _emit_tool_step(tname: str, raw_args: Any, result_rec: Mapping[str, Any]) -> None:
        cmd, options = _extract_command_and_options(tname, raw_args)
        step_id = f"S{len(steps) + 1:03d}"
        tool_steps.setdefault(tname, []).append(step_id)
        if tname in ("skill_tool", "read_skill"):
            sname = _extract_skill_arg(raw_args)
            if sname:
                skills_opened.setdefault(sname, []).append(step_id)
        raw_result = result_rec.get("result")
        if raw_result is None:
            raw_result = result_rec.get("post_rail_result")
        if raw_result is None:
            raw_result = result_rec.get("raw_result")
        if raw_result is None:
            raw_result = result_rec.get("rawOutput")
        if raw_result is None:
            raw_result = result_rec.get("output")
        if raw_result is None:
            raw_result = result_rec.get("content")
        content = _extract_acp_text(raw_result)
        msg_exit = result_rec.get("exit_code")
        if msg_exit is None and str(result_rec.get("status") or "").lower() == "failed":
            msg_exit = 1
        stdout, stderr, exit_code, success, notes = _parse_tool_output(
            content,
            msg_exit=msg_exit,
            metadata=result_rec.get("result_metadata"),
        )
        status, status_note = exit_status(cmd, stdout, stderr, exit_code, success)
        if status_note:
            notes.insert(0, status_note)
        cleaned_out = clean_command_output(cmd, stdout, rules=log_rules, failed_tests=failed_tests)
        cleaned_err = clean_command_output(cmd, stderr, rules=log_rules, failed_tests=failed_tests)
        steps.append(
            Step(
                step_id=step_id,
                role="tool",
                tool=tname,
                command=cmd,
                options=options,
                text=cleaned_out,
                stderr=cleaned_err,
                exit_code=exit_code,
                status=status,
                note="; ".join(notes),
            )
        )

    def _flush_pending_calls() -> None:
        while pending_tool_calls:
            _, p_name, p_args, p_rec = pending_tool_calls.pop(0)
            _emit_tool_step(p_name, p_args, p_rec)

    def _has_result_payload(rec: Mapping[str, Any]) -> bool:
        return any(
            rec.get(field) is not None
            for field in ("result", "post_rail_result", "raw_result", "rawOutput", "output", "content")
        )

    for raw_rec in events:
        rec = _merge_event_record(raw_rec)
        ev_kind = rec.get("event") or rec.get("kind") or rec.get("type")
        session_update = str(rec.get("sessionUpdate") or "")
        if ev_kind == "message" and isinstance(rec.get("role"), str):
            role = str(rec.get("role"))
            if role == "assistant":
                ev_kind = "assistant"
            elif role == "tool":
                ev_kind = "tool_result"
        if ev_kind in ("assistant", "message", "agent_message_chunk"):
            _flush_pending_calls()
            raw_body = rec.get("content") if rec.get("content") is not None else rec.get("text")
            text = _extract_acp_text(raw_body)
            reasoning = _extract_acp_text(rec.get("reasoning_content"))
            is_chunk = ev_kind == "agent_message_chunk" or session_update == "agent_message_chunk"
            can_merge_msg = is_chunk and bool(steps) and steps[-1].role == "assistant"
            if can_merge_msg and not steps[-1].reasoning:
                steps[-1] = replace(steps[-1], text=steps[-1].text + text)
            else:
                step_id = f"S{len(steps) + 1:03d}"
                steps.append(Step(step_id=step_id, role="assistant", text=text, reasoning=reasoning))
        elif ev_kind in ("thought", "agent_thought_chunk"):
            _flush_pending_calls()
            raw_body = rec.get("content") if rec.get("content") is not None else rec.get("text")
            reasoning = _extract_acp_text(raw_body)
            is_chunk = ev_kind == "agent_thought_chunk" or session_update == "agent_thought_chunk"
            can_merge_thought = is_chunk and bool(steps) and steps[-1].role == "assistant"
            if can_merge_thought and not steps[-1].text:
                steps[-1] = replace(steps[-1], reasoning=steps[-1].reasoning + reasoning)
            else:
                step_id = f"S{len(steps) + 1:03d}"
                steps.append(Step(step_id=step_id, role="assistant", text="", reasoning=reasoning))
        elif ev_kind in ("tool_call", "tool_result", "tool_call_update"):
            tname = str(
                rec.get("executed_name")
                or rec.get("tool")
                or rec.get("tool_name")
                or rec.get("name")
                or rec.get("title")
                or "tool"
            )
            raw_args = rec.get("args")
            if raw_args is None:
                raw_args = rec.get("arguments")
            if raw_args is None:
                raw_args = rec.get("rawInput")
            if raw_args is None:
                raw_args = rec.get("input")
            call_id = str(rec.get("tool_call_id") or rec.get("toolCallId") or rec.get("id") or "")
            if ev_kind == "tool_call" and not _has_result_payload(rec):
                pending_tool_calls.append((call_id, tname, raw_args, dict(rec)))
                continue
            if ev_kind in ("tool_result", "tool_call_update") and pending_tool_calls:
                match_idx: int | None = None
                if call_id:
                    for idx, (p_id, _, _, _) in enumerate(pending_tool_calls):
                        if p_id == call_id:
                            match_idx = idx
                            break
                if match_idx is None:
                    match_idx = 0
                _, p_name, p_args, p_rec = pending_tool_calls.pop(match_idx)
                eff_name = str(rec.get("executed_name") or p_name or tname)
                eff_args = raw_args if raw_args is not None else p_args
                merged_result = dict(p_rec)
                merged_result.update(rec)
                _emit_tool_step(eff_name, eff_args, merged_result)
                continue
            _emit_tool_step(tname, raw_args, rec)
    _flush_pending_calls()
    return steps


def _extract_steps(
    exec_out: Mapping[str, Any] | None,
    feedback: Mapping[str, Any],
    artifacts: Mapping[str, str],
    *,
    wrapper: Wrapper,
    log_rules: Sequence[LogRules],
    failed_tests: Sequence[str],
) -> _ExtractedSteps:
    system_prompt = ""
    steps: list[Step] = []
    tools_given: list[str] | None = None
    tool_steps: dict[str, list[str]] = {}
    skills_opened: dict[str, list[str]] = {}
    skills_pinned: list[str] = []

    raw_messages, own_events, tool_events, model_turns, stop_reason = _parse_trace_messages_and_events(
        exec_out, feedback, artifacts
    )

    if isinstance(feedback.get("tools_given"), list):
        tools_given = [str(name) for name in feedback.get("tools_given") or ()]
    if isinstance(feedback.get("skills_pinned"), list):
        skills_pinned = [str(name) for name in feedback.get("skills_pinned") or ()]

    missing_msgs = not isinstance(raw_messages, list) or not raw_messages
    recovered = not missing_msgs and any(isinstance(msg, Mapping) and msg.get("recovered") for msg in raw_messages)
    prompt_only = not missing_msgs and all(
        isinstance(msg, Mapping) and msg.get("role") == "user" for msg in raw_messages
    )
    use_events = missing_msgs or recovered or prompt_only
    if use_events and own_events:
        steps = _extract_event_steps(
            own_events,
            exec_out=exec_out,
            feedback=feedback,
            wrapper=wrapper,
            log_rules=log_rules,
            failed_tests=failed_tests,
            tool_steps=tool_steps,
            skills_opened=skills_opened,
        )
        return _ExtractedSteps(
            system_prompt=system_prompt,
            steps=steps,
            tools_given=tools_given,
            tool_steps=tool_steps,
            skills_opened=skills_opened,
            skills_pinned=skills_pinned,
            iterations_used=model_turns,
            stop_reason=stop_reason,
        )

    if not isinstance(raw_messages, list):
        prompt_text = str(
            (exec_out.get("task_prompt") if isinstance(exec_out, Mapping) else "")
            or feedback.get("input")
            or feedback.get("question")
            or ""
        )
        if prompt_text:
            stripped, was_cut = strip_wrapper(prompt_text, wrapper)
            note = "wrapper cut" if was_cut else ""
            steps.append(Step(step_id="S001", role="user", text=stripped, note=note))
        reply_text = str(
            (exec_out.get("answer") if isinstance(exec_out, Mapping) else "")
            or feedback.get("output")
            or feedback.get("response")
            or ""
        )
        if reply_text:
            steps.append(Step(step_id=f"S{len(steps) + 1:03d}", role="assistant", text=reply_text))
        return _ExtractedSteps(
            system_prompt=system_prompt,
            steps=steps,
            tools_given=tools_given,
            tool_steps=tool_steps,
            skills_opened=skills_opened,
            skills_pinned=skills_pinned,
            iterations_used=model_turns,
            stop_reason=stop_reason,
        )

    counter = 0
    call_lookup: dict[str, tuple[str, str, str, str]] = {}
    unmatched_calls: list[tuple[str, str, str, str]] = []
    matched_call_ids: set[str] = set()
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
            calls: list[str] = []
            for call in msg.get("tool_calls") or ():
                if isinstance(call, Mapping):
                    fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                    cname = str(call.get("name") or fn.get("name") or "")
                    raw_args = call.get("arguments")
                    if raw_args is None:
                        raw_args = fn.get("arguments")
                    call_id = str(call.get("id") or "")
                    if cname:
                        calls.append(cname)
                        cmd, options = _extract_command_and_options(cname, raw_args)
                        sname = _extract_skill_arg(raw_args) if cname in ("skill_tool", "read_skill") else ""
                        if call_id:
                            call_lookup[call_id] = (cname, cmd, options, sname)
                            unmatched_calls.append((call_id, cname, sname, step_id))
                        else:
                            tool_steps.setdefault(cname, []).append(step_id)
                            if sname:
                                skills_opened.setdefault(sname, []).append(step_id)
            steps.append(Step(step_id=step_id, role="assistant", text=content, reasoning=reasoning, calls=tuple(calls)))
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            if call_id:
                matched_call_ids.add(call_id)
            event = tool_events.get(call_id)
            mapped_name, mapped_cmd, mapped_opts, mapped_skill = call_lookup.get(call_id, ("", "", "", ""))
            tname = str(
                (event.get("executed_name") if isinstance(event, Mapping) else "")
                or msg.get("name")
                or msg.get("tool_name")
                or (event.get("tool") if isinstance(event, Mapping) else "")
                or mapped_name
                or "tool"
            )
            cmd = str(msg.get("command") or mapped_cmd or "")
            options = mapped_opts
            if not cmd and isinstance(event, Mapping) and event.get("args") is not None:
                cmd, ev_opts = _extract_command_and_options(tname, event.get("args"))
                if not options:
                    options = ev_opts
            tool_steps.setdefault(tname, []).append(step_id)
            if tname in ("skill_tool", "read_skill"):
                sname = mapped_skill or (_extract_skill_arg(event.get("args")) if isinstance(event, Mapping) else "")
                if sname:
                    skills_opened.setdefault(sname, []).append(step_id)
            stdout, stderr, exit_code, success, notes = _parse_tool_output(
                content,
                msg_exit=msg.get("exit_code"),
                metadata=event.get("result_metadata") if isinstance(event, Mapping) else None,
            )
            status, status_note = exit_status(cmd, stdout, stderr, exit_code, success)
            if status_note:
                notes.insert(0, status_note)
            cleaned_out = clean_command_output(cmd, stdout, rules=log_rules, failed_tests=failed_tests)
            cleaned_err = clean_command_output(cmd, stderr, rules=log_rules, failed_tests=failed_tests)
            steps.append(
                Step(
                    step_id=step_id,
                    role="tool",
                    tool=tname,
                    command=cmd,
                    options=options,
                    text=cleaned_out,
                    stderr=cleaned_err,
                    exit_code=exit_code,
                    status=status,
                    note="; ".join(notes),
                )
            )
    for call_id, cname, sname, asst_step_id in unmatched_calls:
        if call_id not in matched_call_ids:
            tool_steps.setdefault(cname, []).append(asst_step_id)
            if sname:
                skills_opened.setdefault(sname, []).append(asst_step_id)
    return _ExtractedSteps(
        system_prompt=system_prompt,
        steps=steps,
        tools_given=tools_given,
        tool_steps=tool_steps,
        skills_opened=skills_opened,
        skills_pinned=skills_pinned,
        iterations_used=model_turns,
        stop_reason=stop_reason,
    )


def _parse_tool_output(
    content: str,
    *,
    msg_exit: Any = None,
    metadata: Any = None,
) -> tuple[str, str, int | None, bool | None, list[str]]:
    """Extract ``(stdout, stderr, exit_code, success, notes)`` from LiteAgent tool output."""
    notes: list[str] = []
    exit_code: int | None = None
    stderr = ""
    stdout = content
    success: bool | None = True

    if isinstance(msg_exit, int) and not isinstance(msg_exit, bool):
        exit_code = msg_exit
    if isinstance(metadata, Mapping):
        meta_exit = metadata.get("exit_code")
        if exit_code is None and isinstance(meta_exit, int) and not isinstance(meta_exit, bool):
            exit_code = meta_exit
        if metadata.get("timed_out"):
            notes.append("command timed out")
            success = False
        if metadata.get("truncated"):
            notes.append("output truncated by tool")

    stripped = content.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        is_shell_payload = isinstance(parsed, dict) and ("exit_code" in parsed or "returncode" in parsed)
        if not is_shell_payload and isinstance(parsed, dict):
            is_shell_payload = "output" in parsed and "timed_out" in parsed
        if is_shell_payload:
            raw_code = parsed.get("exit_code", parsed.get("returncode"))
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                exit_code = raw_code
            if parsed.get("timed_out"):
                if "command timed out" not in notes:
                    notes.append("command timed out")
                success = False
            if parsed.get("truncated") and "output truncated by tool" not in notes:
                notes.append("output truncated by tool")
            if isinstance(parsed.get("stderr"), str):
                stderr = parsed.get("stderr", "")
            if isinstance(parsed.get("stdout"), str):
                stdout = parsed.get("stdout", "")
            elif isinstance(parsed.get("output"), str):
                stdout = parsed.get("output", "")
            else:
                stdout = ""

    if _TOOL_ERROR.match(stripped):
        success = False
    return stdout, stderr, exit_code, success, notes


def _parse_args_dict(raw_args: Any) -> Mapping[str, Any]:
    if isinstance(raw_args, Mapping):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, Mapping):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def _extract_command_and_options(tool_name: str, raw_args: Any) -> tuple[str, str]:
    parsed = _parse_args_dict(raw_args)
    if not parsed:
        return (str(raw_args) if isinstance(raw_args, str) and raw_args.strip() else ""), ""
    used_cmd_key = ""
    cmd = ""
    for key in ("command", "cmd"):
        if parsed.get(key):
            cmd = str(parsed.get(key))
            used_cmd_key = key
            break
    if not cmd and tool_name in ("skill_tool", "read_skill"):
        for key in ("name", "skill", "skill_name"):
            if parsed.get(key):
                cmd = str(parsed.get(key))
                used_cmd_key = key
                break
    if not cmd:
        for key in ("path", "file_path", "query", "url"):
            if parsed.get(key):
                cmd = str(parsed.get(key))
                used_cmd_key = key
                break
    opts: list[str] = []
    skip_keys = {"command", "cmd", "name", "skill", "skill_name", "content", "text"}
    if used_cmd_key:
        skip_keys.add(used_cmd_key)
    for key, val in sorted(parsed.items()):
        if key in skip_keys or val is None:
            continue
        if val != "" and val is not False:
            opts.append(f"{key}={val}")
    return cmd, ", ".join(opts)


def _extract_skill_arg(raw_args: Any) -> str:
    parsed = _parse_args_dict(raw_args)
    return str(parsed.get("name") or parsed.get("skill") or parsed.get("skill_name") or "")
