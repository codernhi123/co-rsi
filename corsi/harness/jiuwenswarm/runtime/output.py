# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded C observation projection for the pinned Process CLI writer.

The Runtime still observes every original event. Only the JSONL observation
writer coalesces adjacent text fragments; it retains the original writer's
identity, sequence, error handling and terminal-result implementation.
"""

import json
from copy import deepcopy
from dataclasses import is_dataclass, replace

TEXT_TYPES = frozenset(("chat.reasoning", "chat.delta"))
TEXT_BLOCK_BYTES = 8 * 1024
TOOL_EVENT_TYPES = frozenset(("chat.tool_call", "chat.tool_update", "chat.tool_result"))
_CHUNK_METADATA = frozenset(("content", "timestamp", "output_order"))
_OMITTED_PROMPT = "[duplicate model prompt omitted from observation]"


def compact_tool_value(value, *, depth=0):
    """Bound a tool observation without changing the live tool result."""
    if depth == 6:
        return "[observation truncated]"
    if isinstance(value, str):
        return value if len(value) <= 768 else value[:768] + " [observation truncated]"
    if isinstance(value, list):
        return [compact_tool_value(item, depth=depth + 1) for item in value[:24]]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:24]:
            if key == "arguments" and isinstance(item, str):
                try:
                    arguments = json.loads(item)
                except ValueError:
                    pass
                else:
                    result[key] = json.dumps(compact_tool_value(arguments, depth=depth + 1))
                    continue
            result[key] = compact_tool_value(item, depth=depth + 1)
        return result
    return value


def omit_observed_prompt(kind, payload):
    """Omit repeated model prompt text without touching usage fields."""
    if kind == "chat.llm_call_start" and "prompt" in payload:
        return dict(payload, prompt=_OMITTED_PROMPT)
    if kind == "chat.usage_metadata":
        metadata = payload.get("metadata")
        usage = metadata.get("usage_metadata") if isinstance(metadata, dict) else None
        if isinstance(usage, dict) and "prompt" in usage:
            return dict(
                payload,
                metadata=dict(
                    metadata,
                    usage_metadata=dict(usage, prompt=_OMITTED_PROMPT),
                ),
            )
    return payload


def projecting_writer(base, *, measure_event, make_observation, block_bytes=TEXT_BLOCK_BYTES, compact_swebench=False):
    """Adapt the fixed writer seam without changing any upstream source file.

    ``measure_event(writer, event, sequence)`` uses the pinned native codec;
    ``make_observation(writer, payload)`` creates the explicit C audit event.
    Neither callback enters the Runtime or changes native billing summaries.
    """
    if type(block_bytes) is not int or block_bytes < 4:
        raise ValueError("Text observation blocks must accommodate a UTF-8 code point")

    class ProjectingWriter(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._text = bytearray()
            self._template = None
            self._boundary = None
            self._reported = False
            self._input_sequence = 0
            self._projection = dict(
                origin="corsi",
                policy="adjacent_text_utf8_blocks",
                schema_version=1,
                block_bytes=block_bytes,
                description="Text is exact; per-fragment timestamp/output_order use the first fragment. "
                "Wire sizes cover native events only, excluding this C observation and terminal result.",
                input_events=0,
                output_events=0,
                input_event_wire_bytes=0,
                output_event_wire_bytes=0,
                text={
                    kind: dict(input_events=0, output_events=0, input_utf8_bytes=0, output_utf8_bytes=0)
                    for kind in sorted(TEXT_TYPES)
                },
            )

            if compact_swebench:
                self._projection["tool_observations_compacted"] = 0
                self._projection["model_prompts_omitted"] = 0

        @property
        def projection(self):
            return deepcopy(self._projection)

        @property
        def buffered_text_bytes(self):
            return len(self._text)

        def _emit(self, event):
            size = measure_event(self, event, self.sequence)
            super().write_event(event)
            self._projection["output_events"] += 1
            self._projection["output_event_wire_bytes"] += size
            if event.event_type in TEXT_TYPES and isinstance(event.payload.get("content"), str):
                row = self._projection["text"][event.event_type]
                row["output_events"] += 1
                row["output_utf8_bytes"] += len(event.payload["content"].encode("utf-8"))

        def _flush_text(self):
            if self._template is None:
                return
            payload = dict(self._template.payload, content=self._text.decode("utf-8"))
            self._emit(replace(self._template, payload=payload))
            self._text.clear()
            self._template = None
            self._boundary = None

        def write_event(self, event):
            self._check_writable()
            self._projection["input_event_wire_bytes"] += measure_event(self, event, self._input_sequence)
            self._input_sequence += 1
            self._projection["input_events"] += 1
            if compact_swebench and isinstance(event.payload, dict):
                if event.event_type in TOOL_EVENT_TYPES:
                    projected = compact_tool_value(event.payload)
                    counter = "tool_observations_compacted"
                else:
                    projected = omit_observed_prompt(event.event_type, event.payload)
                    counter = "model_prompts_omitted"
                if projected != event.payload:
                    self._projection[counter] += 1
                    event = replace(event, payload=projected)
            payload = event.payload
            content = payload.get("content") if isinstance(payload, dict) else None
            if event.event_type in TEXT_TYPES and isinstance(content, str):
                row = self._projection["text"][event.event_type]
                row["input_events"] += 1
                row["input_utf8_bytes"] += len(content.encode("utf-8"))
            # Unknown text representations and control/completion observations
            # remain exact native events. Never hide an error inside a buffer.
            control_fields = (
                "delta",
                "text",
                "message",
                "answer",
                "error",
                "usage",
                "tool_calls",
                "status",
            )
            eligible = (
                event.event_type in TEXT_TYPES
                and isinstance(content, str)
                and bool(content)
                and is_dataclass(event)
                and event.ok is True
                and event.is_complete is False
                and not event.runtime_completion
                and not any(key in payload for key in control_fields)
            )
            if not eligible:
                self._flush_text()
                self._emit(event)
                return
            boundary = (
                event.event_type,
                event.request_id,
                event.session_id,
                {key: value for key, value in payload.items() if key not in _CHUNK_METADATA},
            )
            if self._template is not None and boundary != self._boundary:
                self._flush_text()
            encoded = content.encode("utf-8")
            while encoded:
                if self._template is None:
                    self._template = replace(
                        event,
                        payload={key: deepcopy(value) for key, value in payload.items() if key != "content"},
                    )
                    self._boundary = deepcopy(boundary)
                available = block_bytes - len(self._text)
                size = min(available, len(encoded))
                try:
                    encoded[:size].decode("utf-8")
                except UnicodeDecodeError as error:
                    size = error.start
                if not size:
                    self._flush_text()
                    continue
                self._text.extend(encoded[:size])
                encoded = encoded[size:]
                if len(self._text) == block_bytes:
                    self._flush_text()

        def write_result(self, result):
            self._check_writable()
            self._flush_text()
            # A startup failure can have no Session. Keep that native failure
            # unchanged rather than manufacturing a protocol identity/result.
            if not self._reported and isinstance(self.session_id, str) and self.session_id.strip():
                super().write_event(make_observation(self, self.projection))
                self._reported = True
            super().write_result(result)

    return ProjectingWriter
