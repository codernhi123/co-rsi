# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Budget structured public evidence without cutting serialized JSON boundaries."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.kernel.evaluation.evaluator import operator_feedback


def public_task_evidence(items, inputs):
    """Project public execution facts; omit repeated transport/grading envelopes."""
    evidence = []
    for item in items:
        outputs = []
        for call in item.get("calls", []):
            if call.get("stage") != "execute":
                continue
            result = call.get("result") or call.get("failure_facts", {})
            output = result.get("output", {}) if isinstance(result, dict) else None
            if isinstance(output, dict):
                outputs.append(
                    {key: output[key] for key in ("task_prompt", "answer", "error", "trace") if key in output}
                )
        evidence.append(
            dict(
                task_id=item["task_id"],
                status=item.get("status"),
                scores=item.get("scores", {}),
                input=inputs.get(item["task_id"], {}),
                outputs=outputs,
            )
        )
    return evidence


def latest_public_task_evidence(items, inputs):
    """Project sanitized Train items with the latest usable answer and execution trace."""
    evidence = []
    for item in items:
        observed = extract_train_item_evidence(item)
        output = {key: observed[key] for key in ("task_prompt", "answer", "trace", "error") if observed[key]}
        evidence.append(
            dict(
                task_id=item["task_id"],
                status=item.get("status"),
                scores=item.get("scores", {}),
                input=inputs.get(item["task_id"], {}),
                outputs=[output] if output else [],
            )
        )
    return evidence


def bounded_evidence(value, limit, marker="[truncated; full evidence retained in ahe-evidence]"):
    """Keep JSON boundaries and share space across evidence, marking omissions.

    Input order expresses priority. In particular a large rollout must not hide
    the debugger overview or every subsequent failed task.
    """

    def encode(item):
        return json.dumps(item, ensure_ascii=False)

    def fit(item, budget):
        if len(encode(item)) <= budget:
            return item
        if isinstance(item, str):
            tail = marker if budget >= len(encode(marker)) else "…"
            lo, hi = 0, len(item)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(encode(item[:mid] + tail)) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            return item[:lo] + tail if len(encode(tail)) <= budget else None
        if isinstance(item, (dict, list)):
            result = {} if isinstance(item, dict) else []
            entries = list(item.items()) if isinstance(item, dict) else list(enumerate(item))
            for index, (key, child) in enumerate(entries):
                overhead = len(encode(str(key))) + 4 if isinstance(item, dict) else 2
                available = budget - len(encode(result)) - overhead
                share = available // max(1, len(entries) - index)
                reduced = fit(child, share) if share >= 4 else None
                candidate = dict(result, **{key: reduced}) if isinstance(item, dict) else [*result, reduced]
                if len(encode(candidate)) > budget:
                    break
                result = candidate
            return result
        return None

    text = encode(value)
    if len(text) <= limit:
        return text
    result = fit(dict(truncated=True, **value), limit) if isinstance(value, dict) else fit(value, limit)
    text = encode(result)
    return text if len(text) <= limit else "0" if limit < 2 else "{}"


def truncate_head_tail(text: str, limit: int, *, label: str = "truncated") -> str:
    """Truncate long text while preserving both head instructions and tail question."""
    if len(text) <= limit:
        return text
    if limit < 80:
        return text[:limit] + f"...[{label}]"
    head = limit // 3
    tail = max(40, limit - head)
    return f"{text[:head]}\n...[{label}]...\n{text[-tail:]}"


def format_trace_events(trace: Any, max_chars: int) -> str:
    """Render structured agent execution traces concisely while skipping transport noise."""
    if isinstance(trace, str):
        return trace[:max_chars] + ("\n...[trace truncated]" if len(trace) > max_chars else "")
    if not isinstance(trace, Sequence):
        raw = json.dumps(trace, ensure_ascii=False, sort_keys=True)
        return raw[:max_chars] + ("\n...[trace truncated]" if len(raw) > max_chars else "")

    lines: list[str] = []
    for entry in trace:
        if not isinstance(entry, Mapping):
            lines.append(str(entry)[:300])
            continue
        ev_type = str(entry.get("type") or "")
        if ev_type == "message":
            msg = entry.get("message")
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role") or "")
            if role in ("system", "user"):
                continue
            parts: list[str] = []
            reasoning = msg.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                parts.append(f"reasoning={reasoning.strip()[:350]}")
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                parts.append(f"tool_calls={json.dumps(tool_calls, ensure_ascii=False)[:350]}")
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(f"content={content.strip()[:500]}")
            if parts:
                lines.append(f"[{role}] " + " | ".join(parts))
        elif ev_type == "runtime_event":
            rec = entry.get("record")
            if not isinstance(rec, Mapping):
                continue
            kind = str(rec.get("kind") or "")
            if kind == "tool_call":
                name = rec.get("executed_name") or rec.get("tool") or "tool"
                args = json.dumps(rec.get("args"), ensure_ascii=False)[:250]
                res = str(rec.get("model_result") or rec.get("result") or "")[:350]
                lines.append(f"[tool_call:{name}] args={args} -> {res}")
            elif kind == "run_end":
                lines.append(f"[run_end] stop_reason={rec.get('stop_reason')} turns={rec.get('turns')}")
        elif ev_type not in ("", "trusted-gateway", "container_resources"):
            if entry.get("agent_id") == "trusted-gateway" or "container_resources" in entry or "max_calls" in entry:
                continue
            lines.append(json.dumps(entry, ensure_ascii=False)[:300])

    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        return rendered[:max_chars] + "\n...[trace truncated]"
    return rendered


def _is_successful_execute_call(call: Mapping[str, Any]) -> bool:
    if call.get("cancelled") or call.get("error"):
        return False
    fail_facts = call.get("failure_facts")
    if isinstance(fail_facts, Mapping) and fail_facts:
        return False
    res = call.get("result")
    if isinstance(res, Mapping):
        out = res.get("output")
        if isinstance(out, Mapping) and out.get("error"):
            return False
    return True


def _sanitize_public_feedback(raw: Any) -> Any:
    if isinstance(raw, Mapping):
        return {k: v for k, v in raw.items() if k != "execution_artifacts"}
    return raw


def extract_train_item_evidence(item: Mapping[str, Any]) -> dict[str, Any]:
    """Extract S-05-sanitized task prompt, answer, trace, public feedback, and execute error.

    Only inspects ``stage == "execute"`` calls (never ``grade`` calls) and prioritizes the
    latest successful execute retry over earlier failed attempts.
    """
    task_prompt = ""
    answer = ""
    trace: Any = item.get("trace") or item.get("execution_trace")
    feedback: Any = _sanitize_public_feedback(item.get("public_feedback"))
    errors: list[str] = []

    if item.get("failed_stage") == "grade":
        errors.append("Grading failed; private grading diagnostics withheld")
    else:
        top_err = item.get("error") or item.get("reason")
        if top_err:
            errors.append(str(top_err))

    calls = item.get("calls")
    if isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
        exec_calls = [
            call for call in calls if isinstance(call, Mapping) and str(call.get("stage") or "") == "execute"
        ]
        if exec_calls:
            successful = [call for call in exec_calls if _is_successful_execute_call(call)]
            primary_call = successful[-1] if successful else exec_calls[-1]
            ordered_calls = [primary_call, *(call for call in reversed(exec_calls) if call is not primary_call)]

            if not successful:
                if primary_call.get("error"):
                    errors.append(f"execute: {primary_call.get('error')}")
                fail_facts = primary_call.get("failure_facts")
                if isinstance(fail_facts, Mapping) and fail_facts:
                    errors.append(f"execute: {json.dumps(fail_facts, ensure_ascii=False)[:300]}")

            for call in ordered_calls:
                res = call.get("result")
                if not isinstance(res, Mapping):
                    continue
                if not answer and res.get("answer") is not None:
                    answer = str(res.get("answer"))
                out = res.get("output")
                if isinstance(out, Mapping):
                    if not task_prompt and isinstance(out.get("task_prompt"), str):
                        task_prompt = out.get("task_prompt") or ""
                    if not answer and out.get("answer") is not None:
                        answer = str(out.get("answer"))
                    if trace is None and out.get("trace"):
                        trace = out.get("trace")
                    if call is primary_call and not successful and out.get("error"):
                        errors.append(str(out.get("error")))
                elif isinstance(out, str) and not answer:
                    answer = out

    if not answer and item.get("output") is not None:
        raw_out = item.get("output")
        answer = raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False, sort_keys=True)

    return {
        "task_prompt": task_prompt,
        "answer": answer,
        "trace": trace,
        "feedback": feedback,
        "error": "; ".join(dict.fromkeys(errors)),
    }


def sanitize_train_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Run Train reports through the kernel S-05 ``operator_feedback`` channel."""
    split = report.get("split")
    if split is not None:
        if split != "train":
            raise ValueError(f"Train evidence formatting requires split='train', got {split!r}")
        sanitized = operator_feedback(dict(report))
        return sanitized if isinstance(sanitized, dict) else {"items": []}
    return dict(report)


def format_train_report_evidence(
    report: Mapping[str, Any],
    *,
    metric: str,
    max_trace_chars: int,
    max_total_chars: int,
) -> str:
    """Format S-05-sanitized public Train per-case scores, prompt, answer, feedback, and traces."""
    safe_report = sanitize_train_report(report)
    sections: list[str] = []
    used = 0
    for item in safe_report.get("items") or ():
        if not isinstance(item, Mapping):
            continue
        task_id = str(item.get("task_id") or "")
        rep = item.get("repetition", 0)
        status = item.get("status", "unknown")
        scores = item.get("scores") or {}
        score_parts: list[str] = []
        if isinstance(scores, Mapping):
            primary_val = scores.get(metric)
            p_str = f"{float(primary_val):.4f}" if isinstance(primary_val, (int, float)) else "N/A"
            score_parts.append(f"{metric}={p_str}")
            for key in sorted(scores):
                if key == metric:
                    continue
                val = scores.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    score_parts.append(f"{key}={float(val):.4f}" if isinstance(val, float) else f"{key}={val}")
        else:
            score_parts.append(f"{metric}=N/A")

        lines = [f"#### Case `{task_id}` (rep={rep}, status={status}, {', '.join(score_parts)})"]
        ev = extract_train_item_evidence(item)
        if ev.get("task_prompt"):
            prompt_limit = max(600, max_trace_chars // 2)
            lines.append(
                "Task Prompt:\n"
                + truncate_head_tail(str(ev.get("task_prompt")), prompt_limit, label="prompt truncated")
            )
        if ev.get("answer"):
            ans_text = str(ev.get("answer"))
            if len(ans_text) > max_trace_chars:
                ans_text = ans_text[:max_trace_chars] + "\n...[answer truncated]"
            lines.append(f"Observed Answer / Output:\n{ans_text}")
        if ev.get("feedback"):
            fb = ev.get("feedback")
            fb_text = fb if isinstance(fb, str) else json.dumps(fb, ensure_ascii=False, sort_keys=True)
            if len(fb_text) > max_trace_chars:
                fb_text = fb_text[:max_trace_chars] + "\n...[feedback truncated]"
            lines.append(f"Public Feedback:\n{fb_text}")
        if ev.get("trace") is not None:
            tr_text = format_trace_events(ev.get("trace"), max_trace_chars)
            if tr_text:
                lines.append(f"Execution Trace:\n{tr_text}")
        if ev.get("error"):
            lines.append(f"Error / Reason: {str(ev.get('error'))[:500]}")

        block = "\n".join(lines)
        remaining = max_total_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[evidence truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no training evidence items available)"


def format_train_before_after_evidence(
    before_report: Mapping[str, Any],
    after_report: Mapping[str, Any],
    *,
    metric: str,
    case_outcomes: Mapping[str, str],
    max_trace_chars: int,
    max_total_chars: int,
) -> str:
    """Format S-05-sanitized comparative pre/post traces prioritized by regression/failure."""
    safe_before = sanitize_train_report(before_report)
    safe_after = sanitize_train_report(after_report)
    priority = {"regressed": 0, "still_failing": 1, "fixed": 2, "still_passing": 3}
    before_by_task: dict[str, list[Mapping[str, Any]]] = {}
    after_by_task: dict[str, list[Mapping[str, Any]]] = {}
    for item in safe_before.get("items") or ():
        if isinstance(item, Mapping):
            before_by_task.setdefault(str(item.get("task_id") or ""), []).append(item)
    for item in safe_after.get("items") or ():
        if isinstance(item, Mapping):
            after_by_task.setdefault(str(item.get("task_id") or ""), []).append(item)

    ordered_tasks = sorted(
        set(before_by_task) | set(after_by_task),
        key=lambda cid: (priority.get(str(case_outcomes.get(cid, "still_passing")), 9), cid),
    )
    half_trace = max(200, max_trace_chars // 2)
    sections: list[str] = []
    used = 0
    for task_id in ordered_tasks:
        outcome = str(case_outcomes.get(task_id, "unknown"))
        b_items = before_by_task.get(task_id) or ()
        a_items = after_by_task.get(task_id) or ()
        b_text = format_train_report_evidence(
            {"items": b_items}, metric=metric, max_trace_chars=half_trace, max_total_chars=half_trace * 2
        )
        a_text = format_train_report_evidence(
            {"items": a_items}, metric=metric, max_trace_chars=half_trace, max_total_chars=half_trace * 2
        )
        block = f"### Case `{task_id}` [{outcome}]\n**BEFORE PATCH:**\n{b_text}\n\n**AFTER PATCH:**\n{a_text}"
        remaining = max_total_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[comparison truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no before/after comparison available)"
