# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project observed JiuwenSwarm and DSH tool calls for comparison."""

import json
import re
import shlex
from collections import Counter, namedtuple

_TraceSnapshot = namedtuple("_TraceSnapshot", "phase call_id tool arguments success message")

FULL_FILE_READ_REQUIRED = "full_file_read_required"
_NATIVE_ACTIONS = {
    "list_files": "locate",
    "glob": "locate",
    "grep": "locate",
    "read_file": "inspect",
    "write_file": "edit",
    "edit_file": "edit",
}
_NATIVE_WRITE_ERRORS = {
    "Error: File has not been fully read yet.": FULL_FILE_READ_REQUIRED,
    "file system operation execution error, execution: write_file, "
    "reason: Cannot operate on a closed database.": "file_lock_closed",
}
_READ_COVERAGE = re.compile(r"You have read (\d+) of (\d+) lines\.")
_READ_CONTINUATION = re.compile(r"Continue with read_file offset=(\d+)")
_NO_CONTENT = "Error: The file exists but no content was returned at offset "
_NUMBERED_FILE_LINE = re.compile(r"^\s*\d+\t")
_CD_PREFIX = re.compile(r"""\A\s*cd[ \t]+(?:[^\s'"\\;&|<>]+|'[^'\r\n]+'|"[^"\r\n]+")[ \t]*&&[ \t]*""")
_SHELL_ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*=")
_PYTHON_EXECUTABLE = re.compile(r"python(?:[23](?:\.\d+)?)?")
_IN_PLACE_OPTIONS = {
    "perl": (re.compile(r"-(?:0[0-7]*|[anplw])+"), re.compile(r"-(?:0[0-7]*|[anplw])*i")),
    "sed": (re.compile(r"-[bEnrsuz]+"), re.compile(r"-[bEnrsuz]*i|--in-place(?:=|$)")),
}
_COMPOUND_SHELL = re.compile(r"[|;\r\n]|(?<![<>])&")
_DSH_EXIT_FOOTER = re.compile(r"\[Command finished with exit code (-?\d+)\]")
_DSH_INTERRUPTION_HEADER = re.compile(
    r"Your command timed out after (\d+) seconds or experienced an OOM error\. "
    r"Below is partial output:"
)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _snapshot(record, backend):
    if backend == "jiuwenswarm":
        kind = record.get("event_type", record.get("type"))
        payload = _object(record.get("payload"))
        call = _object(payload.get("tool_call")) or _object(payload.get("tool"))
        function = _object(call.get("function"))
        arguments = _object(function.get("arguments", call.get("arguments", payload.get("arguments"))))
        return _TraceSnapshot(
            {"chat.tool_call": "call", "chat.tool_result": "result"}.get(kind),
            call.get("tool_call_id", call.get("id", call.get("call_id", payload.get("tool_call_id")))),
            function.get("name", call.get("name", payload.get("tool_name"))),
            arguments,
            payload.get("success"),
            payload.get("rendered_result") if kind == "chat.tool_result" else None,
        )
    kind = record.get("type", record.get("event_type"))
    data = _object(record.get("data"))
    message = _object(data.get("message"))
    error = message.get("isError")
    return _TraceSnapshot(
        {"tool/call": "call", "tool/result": "result"}.get(kind),
        data.get("callId", message.get("toolCallId")),
        data.get("name"),
        _object(data.get("arguments", data.get("input"))),
        not error if isinstance(error, bool) else None,
        None,
    )


def _bash_action(command):
    """Recognize explicit test runners and in-place edits at the start of a command."""
    if not isinstance(command, str):
        return "bash"
    words = shlex.shlex(_CD_PREFIX.sub("", command, count=1), posix=True, punctuation_chars=True)
    words.whitespace_split = True
    try:
        executable = next(words, "")
        while _SHELL_ASSIGNMENT.match(executable):
            executable = next(words, "")
        if executable == "timeout" and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", next(words, "")):
            executable = next(words, "")
        program = executable.rsplit("/", 1)[-1]
        if program in ("pytest", "tox"):
            return "check"
        if _PYTHON_EXECUTABLE.fullmatch(program):
            argument = next(words, "")
            if argument == "-m" and next(words, "") in ("pytest", "unittest", "tox"):
                return "check"
            if argument.rsplit("/", 1)[-1] == "runtests.py":
                return "check"
        if program == "apply_patch":
            argument = next(words, "")
            if argument in ("", "<", "<<", "<<<") or argument.startswith("*** Begin Patch"):
                return "edit"
        if program in _IN_PLACE_OPTIONS:
            neutral, in_place = _IN_PLACE_OPTIONS[program]
            for option in words:
                if in_place.match(option):
                    return "edit"
                # Stop before script text or flags whose arguments we do not parse.
                if not neutral.fullmatch(option):
                    break
    except ValueError:
        pass
    return "bash"


def _dsh_bash_outcome(record, direct):
    """Interpret DSH Bash's result framing without reading arbitrary stdout as status."""
    data = _object(record.get("data"))
    content = _object(data.get("message")).get("content")
    if not isinstance(content, list) or len(content) != 1:
        return {}
    block = _object(content[0])
    text = block.get("text")
    if block.get("type") != "text" or not isinstance(text, str) or not text.strip():
        return {}
    lines = text.rstrip().splitlines()
    interruption = _DSH_INTERRUPTION_HEADER.fullmatch(lines[0])
    if interruption:
        return dict(ok=False, shell_stop="timeout_or_oom", shell_timeout_seconds=int(interruption[1]))
    footer = _DSH_EXIT_FOOTER.fullmatch(lines[-1])
    if not footer:
        return {}
    code = int(footer[1])
    outcome = dict(shell_exit_code=code)
    # A zero status for a pipeline or command list can come from its last command.
    if code != 0 or direct:
        outcome["ok"] = code == 0
    return outcome


def _native_outcome(event, tool, success, message):
    event["ok"] = success
    if not isinstance(message, str):
        return
    if tool == "read_file" and success:
        if message.startswith(_NO_CONTENT) or not message:
            event["content_returned"] = False
            event["lines_returned"] = 0
        else:
            lines = sum(bool(_NUMBERED_FILE_LINE.match(line)) for line in message.splitlines())
            if lines:
                event["content_returned"] = True
                event["lines_returned"] = lines
    if tool == "write_file" and not success:
        for prefix, reason in _NATIVE_WRITE_ERRORS.items():
            if message.startswith(prefix):
                event["failure_reason"] = reason
                break
        if event.get("failure_reason") == FULL_FILE_READ_REQUIRED:
            coverage = _READ_COVERAGE.search(message)
            continuation = _READ_CONTINUATION.search(message)
            if coverage:
                event.update(lines_read=int(coverage[1]), file_lines=int(coverage[2]))
            if continuation:
                event["next_offset"] = int(continuation[1])
    if "failure_reason" in event or event.get("content_returned") is False:
        key = "result_text" if len(message) <= 350 else "result_text_prefix"
        event[key] = message[:350]


def tool_actions(trace, backend):
    """Return observed actions with a stable offset into the original trace."""
    event_type = {"jiuwenswarm": "upstream_record", "dsh": "runtime_event"}[backend]
    calls = {}
    events = []
    for offset, step in enumerate(trace):
        if not isinstance(step, dict) or step.get("type") != event_type:
            continue
        record = _object(step.get("record"))
        phase, call_id, tool, arguments, success, message = _snapshot(record, backend)
        if phase is None:
            continue
        event = dict(trace_index=offset, phase=phase)
        action = _NATIVE_ACTIONS.get(tool, tool) if isinstance(tool, str) else None
        direct = False
        if phase == "call" and tool == "bash":
            command = arguments.get("command")
            action = _bash_action(command)
            if isinstance(command, str):
                direct = not _COMPOUND_SHELL.search(_CD_PREFIX.sub("", command, count=1).strip())
        if isinstance(call_id, str):
            event["call_id"] = call_id
            if phase == "call" and isinstance(tool, str):
                calls[call_id] = (tool, action, direct, offset, arguments)
            if phase == "result" and call_id in calls:
                tool, action, direct, event["call_trace_index"], call_arguments = calls[call_id]
                if backend == "jiuwenswarm" and tool == "read_file":
                    arguments = {**call_arguments, **arguments}
        if isinstance(tool, str):
            event.update(tool=tool, action=action)
        if backend == "dsh" and phase == "result" and tool == "bash":
            if isinstance(success, bool):
                event["tool_ok"] = success
            event.update(_dsh_bash_outcome(record, direct))
        elif backend == "jiuwenswarm" and isinstance(success, bool):
            _native_outcome(event, tool, success, message)
        elif isinstance(success, bool):
            event["ok"] = success
        for key in ("path", "file_path", "command"):
            if isinstance(arguments.get(key), str) and (phase == "call" or "call_trace_index" not in event):
                value = arguments.get(key)
                event["command_prefix" if key == "command" and len(value) > 350 else key] = value[:350]
        if backend == "jiuwenswarm" and tool == "read_file":
            for key in ("offset", "limit"):
                if type(arguments.get(key)) is int:
                    event[key] = arguments.get(key)
        events.append(event)
    return events


def _successful_result(call):
    result = call.get("result")
    if not call.get("error") and isinstance(result, dict):
        return result
    return None


def scored_execution(item):
    """Select the Target and score that completed, ignoring retry artifacts."""
    if item.get("status") != "graded" or item.get("score_source") != "graded":
        return None, None
    calls = item.get("calls", ())
    grade_calls = [index for index, call in enumerate(calls) if call.get("stage") == "grade"]
    grade = None
    if grade_calls:
        grade_index = grade_calls[-1]
        grade = _successful_result(calls[grade_index])
        if grade is None:
            return None, None
        calls = calls[:grade_index]
    for call in reversed(calls):
        if call.get("stage") != "execute":
            continue
        result = _successful_result(call)
        if (
            result is not None
            and result.get("status", "completed") == "completed"
            and isinstance(result.get("output"), dict)
        ):
            return result, grade
    return None, grade


def _artifact_refs(result, prefix):
    return [ref for ref in result.get("artifacts", ()) if ref["path"].startswith(prefix)]


def git_patch_reference(execution):
    """Select the named patch from the execution's published artifacts."""
    from corsi.substrate.preparation import execution_artifact_references

    return execution_artifact_references(execution).get("git_patch")


def is_grade_artifact(path):
    return path.startswith("grading-evidence/") and "/swebench-grades/" in path


def workspace_stop_reasons(trace):
    """Read stop reasons from current and historical workspace traces."""
    for step in trace:
        reason = step.get("reason")
        if step.get("type") in ("workspace_stop", "swebench_stop") and isinstance(reason, str):
            yield reason


def projected_call_counts(events, *, field="tool"):
    return dict(Counter(event[field] for event in events if event.get("phase") == "call" and event.get(field)))


def _write_behavior(events, termination):
    positions, first = {}, None
    rejections = Counter()
    for event in events:
        if event["phase"] == "call":
            positions[event["trace_index"]] = len(positions) + 1
        elif event.get("tool") in ("edit_file", "write_file"):
            if event.get("ok") is False:
                rejections[event.get("failure_reason")] += 1
            elif event.get("ok") is True and first is None:
                call_index = event.get("call_trace_index")
                first = dict(
                    trace_index=event["trace_index"],
                    call_trace_index=call_index,
                    call_position=positions.get(call_index),
                )
    return dict(
        first_successful_write=first,
        write_rejections=sum(rejections.values()),
        full_read_write_rejections=rejections[FULL_FILE_READ_REQUIRED],
        turn_limit=termination == "turn_limit",
    )


def trace_observations(steps, backend):
    """Read complete tool and gateway observations before applying an evidence limit."""
    events = tool_actions(steps or (), backend)
    stops = list(workspace_stop_reasons(steps or ()))
    termination = (stops[-1] if stops else "completed") if steps is not None else None
    evidence = dict(
        events=events,
        event_count=len(events) if steps is not None else None,
        call_counts=projected_call_counts(events),
        call_counts_exact=steps is not None,
        termination=termination,
    )
    if backend == "jiuwenswarm" and steps is not None:
        evidence["behavior"] = _write_behavior(events, termination)
    for row in reversed(steps or ()):
        records = row.get("records")
        if row.get("type") == "trusted_model_gateway" and isinstance(records, list):
            last = _object(records[-1]) if records else {}
            evidence["model_gateway"] = dict(calls=len(records), finish_reason=last.get("finish_reason"))
            break
    return evidence


def evaluation_observations(report):
    """Keep tool behavior separate from the official score of each execution."""
    tasks = []
    content_ids = dict(report["conditions"]["tasks"])
    for item in report["items"]:
        task_id = item["task_id"]
        content_id = content_ids.get(task_id)
        if content_id is None:
            raise ValueError("Trace item is absent from the committed task plan")
        official = item["status"] == "graded" and item.get("score_source", "graded") == "graded"
        task = dict(
            task_id=task_id,
            repetition=item["repetition"],
            official_score=item["scores"].get("resolved") if official else None,
            first_successful_write=None,
            write_rejections=None,
            full_read_write_rejections=None,
            turn_limit=None,
            nonempty_patch=None,
        )
        execution, _ = scored_execution(item)
        output = execution["output"] if execution else {}
        identity = dict(
            snapshot_id=report["snapshot_id"],
            task_id=task_id,
            content_id=content_id,
            repetition=item["repetition"],
        )
        if all(output.get(key) == value for key, value in identity.items()):
            patch = output.get("model_patch")
            task["nonempty_patch"] = bool(patch.strip()) if isinstance(patch, str) else None
            trace = output.get("trace")
            if isinstance(trace, list) and trace:
                task.update(trace_observations(trace, "jiuwenswarm")["behavior"])
        tasks.append(task)
    usage = []
    for item in report["items"]:
        for call in item["calls"]:
            if call["stage"] == "execute":
                usage.append((call.get("result") or call.get("failure_facts") or {}).get("token_usage") or {})
    return dict(
        tasks=tasks,
        snapshot_id=report["snapshot_id"],
        complete=report["complete"],
        known_model_calls=sum(row.get("call_count") or 0 for row in usage),
        known_tokens=sum(
            sum((row.get("usage") or {}).get(key) or 0 for key in ("input_tokens", "output_tokens")) for row in usage
        ),
    )


def scored_trace(item, *, backend, content_id, private_grade=False):
    """Read one scored task's output and distinguish missing evidence from 0."""
    execution, grade = scored_execution(item)
    if execution is None:
        return None
    output = execution["output"]
    if (
        output.get("task_id") != item["task_id"]
        or output.get("content_id") != content_id
        or any(output.get(key) != item[key] for key in ("repetition", "snapshot_id"))
    ):
        raise ValueError("Scored trace and task identity differ")
    patch = output.get("model_patch")
    score = item.get("scores", {}).get("resolved")
    if not isinstance(patch, str) or type(score) not in (float, int) or score not in (0, 1):
        return None
    patch_ref = git_patch_reference(execution)
    if patch_ref is None:
        return None
    traces = [ref for ref in _artifact_refs(execution, "agent-outputs/") if ref != patch_ref]
    grades = [ref for ref in (grade or {}).get("artifacts", ()) if is_grade_artifact(ref["path"])]
    if len(traces) != 1 or (private_grade and len(grades) != 1):
        return None
    return dict(
        snapshot_id=item["snapshot_id"],
        resolved=score,
        trace=traces[0],
        grade=grades[0] if private_grade else None,
        patch_empty=not patch.strip(),
        patch_sha256=patch_ref["sha256"],
        **trace_observations(output.get("trace"), backend),
    )


def trace_event_groups(events):
    """Group observed actions and results before applying an evidence limit."""
    groups = []
    linked = {}
    calls_by_index = {}
    for event in events:
        if "trace_index" not in event:
            continue
        call_group = calls_by_index.get(event.get("call_trace_index"))
        if call_group is not None and event.get("phase") == "result":
            call_group.append(event)
            continue
        call_id = event.get("call_id")
        if isinstance(call_id, str) and call_id:
            if call_id not in linked or event.get("phase") == "call":
                linked[call_id] = []
                groups.append(linked[call_id])
            linked[call_id].append(event)
        else:
            groups.append([event])
        if event.get("phase") == "call":
            calls_by_index[event["trace_index"]] = groups[-1]
    return groups


def trace_group_priority(group):
    """Prefer edits and checks, then other observed failures."""
    if any(event.get("action") in ("edit", "check") for event in group):
        return 0
    if any(event.get("ok") is False or event.get("tool_ok") is False for event in group):
        return 1
    return 2
