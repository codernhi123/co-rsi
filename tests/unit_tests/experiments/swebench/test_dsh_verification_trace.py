# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json

import pytest

from corsi.adapters.benchmark.swebench.reports.reference import _freeze_reference_events
from corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison import trace_excerpt
from corsi.contracts.trace_evidence import tool_actions


def _bash_call(call_id, command):
    return dict(
        type="runtime_event",
        record=dict(
            type="tool/call",
            data=dict(callId=call_id, name="bash", arguments=dict(command=command)),
        ),
    )


def _bash_result(call_id, text, *, protocol_error=False):
    return dict(
        type="runtime_event",
        record=dict(
            type="tool/result",
            data=dict(
                message=dict(
                    toolCallId=call_id,
                    isError=protocol_error,
                    content=[dict(type="text", text=text)],
                )
            ),
        ),
    )


@pytest.mark.parametrize(
    ("command", "action"),
    [
        ("pytest tests/test_one.py", "check"),
        ("grep 'pytest tests/test_one.py' README.md", "bash"),
    ],
)
def test_dsh_verification_requires_an_explicit_runner(command, action):
    event = tool_actions([{}, _bash_call("sample", command)], "dsh")[0]
    assert event == dict(
        trace_index=1,
        phase="call",
        tool="bash",
        action=action,
        call_id="sample",
        command=command,
    )


@pytest.mark.parametrize(
    ("command", "action"),
    [
        ("cd /work && perl -0pi -e 's/old/new/g' module.py", "edit"),
        ("perl -0777 -pi.bak -e 's/old/new/g' module.py", "edit"),
        ("sed -E -i.bak 's/old/new/' module.py", "edit"),
        ("sed --in-place 's/old/new/' module.py", "edit"),
        ("apply_patch <<'PATCH'\n*** Begin Patch\n*** End Patch\nPATCH", "edit"),
        ("apply_patch --help", "bash"),
        ("sed -n '10,20p' module.py", "bash"),
        ("sed -e '-i' module.py", "bash"),
        ("perl -pe 's/old/new/g' module.py", "bash"),
        ("grep 'perl -0pi' README.md", "bash"),
    ],
)
def test_dsh_bash_projects_explicit_edits_and_their_outcomes(command, action):
    call, result = tool_actions(
        [_bash_call("edit", command), _bash_result("edit", "[Command finished with exit code 127]")],
        "dsh",
    )

    assert call == dict(trace_index=0, phase="call", tool="bash", action=action, call_id="edit", command=command)
    assert result == dict(
        trace_index=1,
        phase="result",
        tool="bash",
        action=action,
        call_id="edit",
        call_trace_index=0,
        tool_ok=True,
        shell_exit_code=127,
        ok=False,
    )


@pytest.mark.parametrize(
    ("command", "result_text", "protocol_error", "outcome"),
    [
        (
            "pytest tests/test_one.py",
            "Output\n[Command finished with exit code 1]",
            False,
            dict(tool_ok=True, shell_exit_code=1, ok=False),
        ),
        (
            "grep 'match' | head",
            "Your command timed out after 300 seconds or experienced an OOM error. Below is partial output:\npartial",
            False,
            dict(tool_ok=True, ok=False, shell_stop="timeout_or_oom", shell_timeout_seconds=300),
        ),
    ],
)
def test_dsh_bash_outcome_distinguishes_tool_ack_and_shell_status(command, result_text, protocol_error, outcome):
    _, result = tool_actions(
        [_bash_call("run", command), _bash_result("run", result_text, protocol_error=protocol_error)],
        "dsh",
    )
    action = "bash" if command.startswith("grep") else "check"
    assert result == dict(
        trace_index=1, phase="result", tool="bash", action=action, call_id="run", call_trace_index=0, **outcome
    )


@pytest.mark.parametrize(
    ("message", "success", "reason"),
    [
        ("Error: File has not been fully read yet. You have read 400 of 550 lines.", False, "full_file_read_required"),
        (
            "file system operation execution error, execution: write_file, "
            "reason: Cannot operate on a closed database.",
            False,
            "file_lock_closed",
        ),
        ("Unknown write error for a private path", False, None),
        ("Error: File has not been fully read yet.", True, None),
    ],
)
def test_native_write_results_project_known_failure_reasons_only(message, success, reason):
    call = dict(
        type="upstream_record",
        record=dict(event_type="chat.tool_call", payload=dict(tool_call=dict(tool_call_id="write", name="write_file"))),
    )
    result = dict(
        type="upstream_record",
        record=dict(
            event_type="chat.tool_result",
            payload=dict(tool_call_id="write", success=success, rendered_result=message),
        ),
    )
    _, evidence = tool_actions([call, result], "jiuwenswarm")

    expected = dict(
        trace_index=1, phase="result", tool="write_file", action="edit", call_id="write", call_trace_index=0, ok=success
    )
    if reason:
        expected.update(failure_reason=reason, result_text=message)
    if reason == "full_file_read_required":
        expected.update(lines_read=400, file_lines=550)
    assert evidence == expected


def test_dsh_verification_survives_reference_freeze_and_ahe_excerpt():
    ordinary = [_bash_call(str(i), f"cat {'long_' * 50}.{i}") for i in range(24)]
    runner = "cd /sandbox/work && python3 -m pytest tests/test_example.py"
    check = _bash_call("run", runner)
    result = _bash_result("run", "Output\n[Command finished with exit code 1]")
    projected = tool_actions([*ordinary, check, result, *ordinary], "dsh")
    frozen = _freeze_reference_events(projected, limit=32)
    assert len(frozen) == 33
    assert frozen[0] == dict(omitted_events=len(projected) - 32)
    assert [i["trace_index"] for i in frozen[1:]] == sorted(i["trace_index"] for i in frozen[1:])

    budget = 60000 // (24 * 2)
    encoded = trace_excerpt(frozen, budget)
    assert len(encoded) <= budget
    verification = [event for event in json.loads(encoded)["events"] if event["action"] == "check"]
    assert verification == [
        dict(trace_index=24, phase="call", tool="bash", action="check", call_id="run", command=runner),
        dict(
            trace_index=25,
            phase="result",
            tool="bash",
            action="check",
            call_id="run",
            call_trace_index=24,
            tool_ok=True,
            shell_exit_code=1,
            ok=False,
        ),
    ]


@pytest.mark.parametrize("long_command", [False, True])
def test_dsh_late_in_place_edit_survives_reference_freeze_and_excerpt(long_command):
    before = [_bash_call(f"before-{i}", f"cat {'old_' * 70}.{i}") for i in range(33)]
    after = [_bash_call(f"after-{i}", f"cat {'new_' * 70}.{i}") for i in range(33)]
    old_value = "old_value" * (33 if long_command else 1)
    command = f"cd /work && perl -0pi -e 's/{old_value}/new/' module.py"
    projected = tool_actions(
        [*before, _bash_call("edit", command), _bash_result("edit", "[Command finished with exit code 0]"), *after],
        "dsh",
    )

    encoded = trace_excerpt(_freeze_reference_events(projected, limit=32), 400)

    assert len(encoded) <= 400
    excerpt = json.loads(encoded)
    call, result = projected[33:35]
    actual_call, actual_result = [event for event in excerpt["events"] if event["action"] == "edit"]
    if long_command:
        call = {key: value for key, value in call.items() if key != "command"}
        prefix = actual_call["command_prefix"]
        assert "perl -0pi" in prefix and command.startswith(prefix) and len(prefix) < len(command)
        call["command_prefix"] = prefix
        if "call_id" not in actual_call:
            del call["call_id"], result["call_id"]
    assert (actual_call, actual_result) == (call, result)
    tight = json.loads(trace_excerpt(excerpt["events"], 150))
    assert all(event["action"] != "edit" for event in tight["events"])
