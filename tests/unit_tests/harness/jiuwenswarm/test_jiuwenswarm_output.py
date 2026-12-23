# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""C observation projection preserves text and the native writer contract."""

import io
import json
from copy import deepcopy
from dataclasses import dataclass, replace

import pytest

from corsi.harness.jiuwenswarm.runtime import output


@dataclass
class Event:
    payload: dict
    request_id: str = "request"
    session_id: str | None = "session"
    ok: bool = True
    is_complete: bool = False
    runtime_completion: str | None = None

    @property
    def event_type(self):
        return self.payload.get("event_type", "")


def native_record(selected_writer, event, sequence):
    return dict(
        type="event",
        sequence=sequence,
        request_id=selected_writer.request_id,
        session_id=selected_writer.session_id,
        event_type=event.event_type,
        payload=deepcopy(event.payload),
    )


class Writer:
    """Minimal writer oracle: ordered events then exactly one unchanged result."""

    def __init__(self, *, session_id="session", stream=None):
        self.sequence = 0
        self.request_id = "request"
        self.session_id = session_id
        self.final_written = False
        self.broken = False
        self.records = []
        self.stream = stream or io.StringIO()

    def _check_writable(self):
        if self.broken:
            raise BrokenPipeError("broken")
        if self.final_written:
            raise ValueError("terminal result has already been written")

    def write_event(self, event):
        self._check_writable()
        record = native_record(self, event, self.sequence)
        self.stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.records.append(record)
        self.sequence += 1

    def write_result(self, result):
        self._check_writable()
        record = dict(
            deepcopy(result),
            sequence=self.sequence,
            request_id=self.request_id,
            session_id=self.session_id,
        )
        self.stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.records.append(record)
        self.sequence += 1
        self.final_written = True


def writer(*, block_bytes=8192, compact_swebench=False, **kwargs):
    def measure(selected, event, sequence):
        return len((json.dumps(native_record(selected, event, sequence), ensure_ascii=False) + "\n").encode())

    selected = output.projecting_writer(
        Writer,
        measure_event=measure,
        make_observation=lambda selected, payload: Event(dict(payload, event_type="corsi.output_projection")),
        block_bytes=block_bytes,
        compact_swebench=compact_swebench,
    )
    return selected(**kwargs)


def text(kind, fragment, *, phase="phase", order=1, timestamp=1, **values):
    return Event(
        dict(
            event_type=kind,
            content=fragment,
            execution_id="execution",
            output_phase_id=phase,
            output_order=order,
            timestamp=timestamp,
            **values,
        )
    )


def content(records, kind):
    return "".join(row["payload"]["content"] for row in records if row.get("event_type") == kind)


def finish(selected, status="completed"):
    result = dict(
        type="result",
        status=status,
        exit_code=0 if status == "completed" else 1,
        error=None if status == "completed" else dict(code=status),
        usage=dict(total_tokens=8),
    )
    original = deepcopy(result)
    selected.write_result(result)
    assert result == original
    assert {
        key: value for key, value in selected.records[-1].items() if key not in ("sequence", "request_id", "session_id")
    } == original
    assert [row["sequence"] for row in selected.records] == list(range(len(selected.records)))
    return result


def test_swebench_projection_bounds_tool_transcripts_without_changing_native_events():
    selected = writer(compact_swebench=True)
    large = "file contents" * 20000
    call = Event(
        dict(
            event_type="chat.tool_call",
            tool_call={
                "id": "abc",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "package/module.py", "content": large}),
                },
            },
        )
    )
    result = Event(
        dict(
            event_type="chat.tool_result",
            tool_name="write_file",
            tool_call_id="abc",
            success=True,
            result=large,
            rendered_result=large,
        )
    )
    originals = deepcopy([call, result])
    selected.write_event(call)
    selected.write_event(result)
    finish(selected)
    assert [call, result] == originals
    args = json.loads(selected.records[0]["payload"]["tool_call"]["function"]["arguments"])
    assert args["path"] == "package/module.py"
    assert len(args["content"]) < 900
    observed = selected.records[1]["payload"]
    assert observed["tool_call_id"] == "abc" and observed["success"] is True
    assert len(selected.stream.getvalue()) < 6000
    assert selected.projection["tool_observations_compacted"] == 2


def test_swebench_projection_omits_duplicate_prompt_and_preserves_bill():
    selected = writer(compact_swebench=True)
    prompt = "duplicated prompt context " * 10000
    native_usage = dict(input_tokens=42, output_tokens=5, total_tokens=47, prompt=prompt)
    before = Event(dict(event_type="chat.llm_call_start", prompt=prompt, llm_start_ts=1))
    billed = Event(dict(event_type="chat.usage_metadata", metadata={"usage_metadata": native_usage}))
    selected.write_event(before)
    selected.write_event(billed)
    finish(selected)
    assert len(selected.stream.getvalue()) < 5000
    assert before.payload["prompt"] == prompt and native_usage["prompt"] == prompt
    archived = selected.records[1]["payload"]["metadata"]["usage_metadata"]
    assert {k: v for k, v in archived.items() if k != "prompt"} == dict(
        input_tokens=42,
        output_tokens=5,
        total_tokens=47,
    )
    assert selected.projection["model_prompts_omitted"] == 2


@pytest.mark.parametrize("kind", ["chat.delta"])
def test_long_multibyte_text_is_exact_and_every_buffer_and_block_is_bounded(kind, monkeypatch):
    input_event = None
    templates_checked = 0

    def observe_copy(source, *, payload):
        nonlocal templates_checked
        copied_event = replace(source, payload=payload)
        # Template construction copies the input event. Flushing copies the template.
        if source is input_event:
            assert "content" not in copied_event.payload, "Buffered template retains event content"
            templates_checked += 1
        return copied_event

    monkeypatch.setattr(output, "replace", observe_copy)

    selected = writer()
    pieces = ["a😀中\n"] * 10000 + ["😀" * 6000]
    for index, piece in enumerate(pieces):
        input_event = text(kind, piece, order=index, timestamp=index)
        original = deepcopy(input_event)
        selected.write_event(input_event)
        assert input_event == original
        assert selected.buffered_text_bytes <= 8192
    finish(selected)
    assert content(selected.records, kind) == "".join(pieces)
    chunks = [row for row in selected.records if row.get("event_type") == kind]
    assert templates_checked == len(chunks)
    assert all(len(row["payload"]["content"].encode()) <= 8192 for row in chunks)
    assert len(chunks) < 20
    audit = selected.records[-2]["payload"]
    assert audit["origin"] == "corsi" and audit["block_bytes"] == 8192
    row = audit["text"][kind]
    assert row["input_events"] == len(pieces) and row["output_events"] == len(chunks)
    assert row["input_utf8_bytes"] == row["output_utf8_bytes"] == len("".join(pieces).encode())


def test_phase_type_and_every_nontext_boundary_preserve_order_and_native_payloads():
    selected = writer(block_bytes=8)
    events = [
        text("chat.reasoning", "一", timestamp=1),
        text("chat.reasoning", "二", timestamp=2),
        text("chat.reasoning", "三", phase="next"),
        text("chat.delta", "pre"),
        Event(dict(event_type="chat.tool_call", tool_name="read_file", arguments={"path": "public.txt"})),
        Event(dict(event_type="chat.tool_result", content="tool result")),
        text("chat.delta", "4"),
        text("chat.delta", "2"),
        Event(dict(event_type="chat.usage_summary", usage={"total_tokens": 8})),
        Event(dict(event_type="chat.final", content="42")),
    ]
    originals = deepcopy(events)
    for event in events:
        selected.write_event(event)
    finish(selected)
    assert events == originals
    native = [
        row for row in selected.records if row["type"] == "event" and row["event_type"] != "corsi.output_projection"
    ]
    assert [(row["event_type"], row["payload"].get("content")) for row in native] == [
        ("chat.reasoning", "一二"),
        ("chat.reasoning", "三"),
        ("chat.delta", "pre"),
        ("chat.tool_call", None),
        ("chat.tool_result", "tool result"),
        ("chat.delta", "42"),
        ("chat.usage_summary", None),
        ("chat.final", "42"),
    ]
    assert native[1]["payload"]["output_phase_id"] == "next"
    for event in (events[4], events[5], events[8], events[9]):
        (row,) = [row for row in native if row["event_type"] == event.event_type]
        assert row["payload"] == event.payload


@pytest.mark.parametrize("status", ["failed"])
def test_failure_and_cancel_flush_tail_before_the_same_native_result(status):
    selected = writer()
    selected.write_event(text("chat.reasoning", "tail😀"))
    finish(selected, status)
    assert selected.records[0]["payload"]["content"] == "tail😀"
    assert selected.records[-2]["event_type"] == "corsi.output_projection"
    assert selected.records[-1]["status"] == status
    no_session = writer(session_id=None)
    finish(no_session, "failed")
    assert len(no_session.records) == 1 and no_session.records[0]["type"] == "result"
    assert no_session.records[0]["session_id"] is None


@pytest.mark.parametrize("patch", [dict(ok=False)])
def test_controlled_text_event_is_not_coalesced_or_mutated(patch):
    selected = writer()
    selected.write_event(text("chat.delta", "before"))
    event = text("chat.delta", "control", extra={"value": "original"})
    for key, value in patch.items():
        setattr(event, key, value)
    original = deepcopy(event)
    selected.write_event(event)
    event.payload["extra"]["value"] = "changed by runtime"
    assert event.payload["content"] == original.payload["content"]
    assert [row["payload"]["content"] for row in selected.records] == ["before", "control"]
    assert selected.records[1]["payload"]["extra"] == {"value": "original"}
    finish(selected, "failed")


def test_projection_is_detached_and_writes_after_terminal_or_broken_pipe_fail():
    selected = writer()
    selected.write_event(text("chat.delta", "42"))
    detached = selected.projection
    detached["text"]["chat.delta"]["input_events"] = 999
    assert selected.projection["text"]["chat.delta"]["input_events"] == 1
    finish(selected)
    with pytest.raises(ValueError, match="terminal"):
        selected.write_event(text("chat.reasoning", "late"))
    with pytest.raises(ValueError, match="terminal"):
        finish(selected)
    broken = writer()
    broken.broken = True
    with pytest.raises(BrokenPipeError):
        broken.write_event(text("chat.reasoning", "late"))
    assert broken.projection["input_events"] == 0
