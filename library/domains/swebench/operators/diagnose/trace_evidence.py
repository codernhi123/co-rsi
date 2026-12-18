# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compact SWE-bench trace evidence under a model-facing budget."""

import json

from library.domains.swebench.trace import (
    FULL_FILE_READ_REQUIRED,
    projected_call_counts,
    trace_event_groups,
    trace_group_priority,
)

TRACE_SIDES = ("jiuwenswarm", "dsh", "historical_jiuwenswarm")


def trace_event_count(events):
    """Count projected events and the events represented by frozen omission markers."""
    return sum(event.get("omitted_events", 1) for event in events)


def trace_excerpt(events, limit, *, call_counts=None, call_counts_exact=None, event_count=None, compact_json=True):
    """Keep linked calls and results together under the character budget."""

    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":") if compact_json else None)

    full = encode(events)
    if len(full) <= limit:
        return full
    count = event_count if event_count is not None else trace_event_count(events)
    actions = call_counts if call_counts is not None else projected_call_counts(events, field="action")
    excerpt = dict(calls=actions, events=[], omitted_events=count)
    if call_counts_exact is not None:
        excerpt["call_counts_exact"] = call_counts_exact
    elif any("omitted_events" in event for event in events):
        excerpt["call_counts_exact"] = False
    if len(encode(excerpt)) > limit:
        excerpt.pop("calls")
        excerpt.pop("call_counts_exact", None)
    if len(encode(excerpt)) > limit:
        return "[]" if limit >= 2 else "0"

    groups, seen = [], set()
    linked = trace_event_groups(events)
    rejected = next((group for group in linked if group[-1].get("failure_reason") == FULL_FILE_READ_REQUIRED), None)
    read_required = rejected[-1] if rejected else None
    rejected_path = rejected[0].get("file_path") if rejected else None
    next_offset = read_required.get("next_offset") if read_required else None
    continued, accepted = False, False
    for group in linked:
        outcome = group[-1]
        kind_fields = (
                "action",
                "phase",
                "ok",
                "failure_reason",
                "tool_ok",
                "shell_exit_code",
                "shell_stop",
                "content_returned",
        )
        kind = tuple(outcome.get(key) for key in kind_fields)
        priority = trace_group_priority(group)
        path = group[0].get("file_path")
        same_file = not rejected_path or not path or rejected_path == path
        continued_read = (
            next_offset is not None and outcome.get("offset") == next_offset and outcome.get("content_returned") is True
        )
        if read_required and same_file and outcome["trace_index"] >= read_required["trace_index"]:
            if outcome is read_required:
                priority = -3
            elif not accepted and outcome.get("tool") == "write_file" and outcome.get("ok") is True:
                priority, accepted = -2, True
            elif not continued and continued_read:
                priority, continued = 0, True
        if outcome.get("content_returned") is False:
            priority = min(priority, 1)
        groups.append(((priority, kind in seen, "failure_reason" not in outcome), group))
        seen.add(kind)

    fields = (
        "trace_index",
        "phase",
        "tool",
        "action",
        "call_id",
        "call_trace_index",
        "ok",
        "failure_reason",
        "tool_ok",
        "shell_exit_code",
        "shell_stop",
        "shell_timeout_seconds",
        "offset",
        "limit",
        "content_returned",
        "lines_returned",
        "lines_read",
        "file_lines",
        "next_offset",
    )
    retained = {}

    def retain(projections, summary=None):
        nonlocal retained, excerpt
        for projection in projections:
            trial = {**retained, **{event["trace_index"]: event for event in projection}}
            ordered = [event for _, event in sorted(trial.items())]
            value = dict(excerpt if summary is None else summary, events=ordered, omitted_events=count - len(ordered))
            if len(encode(value)) <= limit:
                retained, excerpt = trial, value
                return True
        return False

    planned = []
    for (priority, *_), group in sorted(groups, key=lambda entry: entry[0]):
        core = [{key: event[key] for key in fields if key in event} for event in group]
        compact = core
        if len(core) > 1 and core[0].get("phase") == "call":
            call_index = core[0]["trace_index"]
            compact = [{key: value for key, value in row.items() if key != "call_id"} for row in core]
            for result in compact[1:]:
                result["call_trace_index"] = call_index
        planned.append((group, core, compact))
        if priority < 0:
            if not retain((compact,)) and not retained:
                retain((compact,), {})

    for group, core, compact in planned:
        detail_fields = ("file_path", "path", "command", "command_prefix", "result_text", "result_text_prefix")
        projections = []
        for projection in (core, compact):
            projections.append(
                [
                    dict(row, **{key: event[key] for key in detail_fields if key in event})
                    for row, event in zip(projection, group, strict=True)
                ]
            )
        if any("result_text" in event or "result_text_prefix" in event for event in group):
            projections.append(
                [
                    dict(row, **{key: event[key] for key in ("result_text", "result_text_prefix") if key in event})
                    for row, event in zip(compact, group, strict=True)
                ]
            )
        for length in (120, 64):
            prefixes = []
            for row, event in zip(compact, group, strict=True):
                extra = {}
                for field in ("command", "result_text"):
                    value = event.get(field) or event.get(f"{field}_prefix")
                    if value:
                        extra[f"{field}_prefix"] = value[:length]
                prefixes.append(dict(row, **extra))
            projections.append(prefixes)
        if not retain((*projections, core, compact)) and not retained:
            retain((compact,), {})
    return encode(excerpt)


def excerpt_events(excerpt):
    """Read either the original list or its budgeted envelope."""
    if isinstance(excerpt, dict):
        return excerpt["events"]
    return excerpt if isinstance(excerpt, list) else []
