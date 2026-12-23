# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Receive redacted candidate events independently of the terminal receipt."""

import json

from corsi.substrate.json_io import load_json_strict
from corsi.substrate.telemetry.log_redaction import redact


def interrupted_delegations(events, reason):
    """Close delegated sessions whose process stopped before emitting its terminal event."""
    active = {}
    for event in events:
        key = event.get("delegation_id")
        if not isinstance(key, str) or not key:
            continue
        if event.get("kind") == "delegation_start":
            active[key] = dict(event, kind="delegation_end", stop_reason=reason, turns=0)
        elif event.get("kind") == "delegation_end":
            active.pop(key, None)
        elif event.get("kind") == "model_turn" and key in active:
            active[key]["turns"] += 1
    for event in active.values():
        event.pop("t", None)
        event["recovered"] = True
        yield event


class TaskAudit:
    def __init__(self, stream, secrets, on_event=None):
        self.stream, self.secrets = stream, secrets
        self.on_event = on_event
        self.pending = b""
        self.events = []
        self.messages = []
        self.result = None

    def receive(self, chunk):
        *frames, self.pending = (self.pending + chunk).split(b"\n")
        for frame in frames:
            try:
                value = load_json_strict(frame)
                if not isinstance(value, dict):
                    continue
                value = redact(value, self.secrets)
                event = value.get("event")
                if (
                    isinstance(event, dict)
                    and isinstance(event.get("kind"), str)
                    and event["kind"] not in {"model_usage", "trusted_model_gateway", "task_container"}
                ):
                    self.record(event)
                    if event.get("kind") == "run_start" and isinstance(event.get("question"), str):
                        self.messages.append(dict(role="user", content=event["question"], recovered=True))
                    elif (
                        event["kind"] == "assistant"
                        and not event.get("delegation_id")
                        and isinstance(event.get("content"), str)
                    ):
                        self.messages.append(dict(role="assistant", content=event["content"], recovered=True))
                elif isinstance(value.get("result"), dict):
                    self.result = value["result"]
            except (TypeError, ValueError):
                continue

    def record(self, event):
        self.events.append(event)
        self.stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.stream.flush()
        if self.on_event is not None:
            self.on_event(event)


def read_broker_logs(encoded, *, interruption="interrupted"):
    """Interpret LiteAgent events, including retained logs from older Task images."""
    import base64

    from corsi.substrate.sandbox.payload import stdout_bytes
    from corsi.substrate.sandbox.task_entry import read_event_frames

    if not encoded:
        return {}, []
    output = stdout_bytes(base64.b64decode(encoded, validate=True))
    result, events = read_event_frames(output, archived_key="corsi_liteagent_event")
    if not result:
        events.extend(interrupted_delegations(tuple(events), interruption))
    return result, [dict(type="runtime_event", agent_id="liteagent", record=event) for event in events]
