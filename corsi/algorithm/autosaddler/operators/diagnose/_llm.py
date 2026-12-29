# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared LLM invocation and formatting helpers for AutoSaddler diagnose/readonly operators."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.orchestration.worker_capability import invoke_worker

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def normalize_token(raw: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())


def format_visible_files(parent: Any, max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    files = getattr(parent, "files", {}) or {}
    for path, entry in sorted(files.items()):
        raw = entry.content if hasattr(entry, "content") else entry
        if not isinstance(raw, bytes):
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        block = f"### {path}\n```\n{text}\n```"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no UTF-8 visible files)"


def parse_json_object(reply: Any) -> dict[str, Any] | None:
    if isinstance(reply, dict):
        return reply
    raw = str(reply or "").strip()
    if not raw:
        return None
    fenced = _FENCED_JSON_RE.findall(raw)
    candidates = [*reversed(fenced), raw]
    decoder = json.JSONDecoder()
    for chunk in candidates:
        trimmed = chunk.strip()
        try:
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pos = trimmed.find("{")
            if pos != -1:
                try:
                    parsed, _ = decoder.raw_decode(trimmed, pos)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return None


def invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or ctx.llm is None:
        raise ValueError("AutoSaddler requires managed model and artifact capabilities")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    ctx.record(f"{name}-input", {"messages": messages})
    if callable(getattr(ctx.llm, "invoke", None)):
        output, _ = invoke_worker(
            ctx,
            f"{name}-response",
            messages=messages,
            error_artifact=f"{name}-error",
        )
        return str(output)
    raw = ctx.llm.ask(f"{system_prompt}\n\n{user_message}")
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(f"{name}-response", {"content": text})
    return text


def invoke_validated_json(
    ctx: Any,
    name: str,
    system_prompt: str,
    user_message: str,
    *,
    max_attempts: int,
    validator: Any,
) -> dict[str, Any]:
    last_error = "invalid JSON response"
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + f"\n\n[FORMAT CORRECTION] Previous response failed validation: {last_error}. "
                "Return ONLY one valid JSON object matching the exact schema."
            )
        )
        reply = invoke_text(ctx, call_name, system_prompt, prompt)
        parsed = parse_json_object(reply)
        if parsed is None:
            last_error = "response did not contain a valid JSON object"
            continue
        validated, error = validator(parsed)
        if validated is not None and error is None:
            return validated
        last_error = error or "schema validation failed"
    raise ValueError(f"{name} failed after {max(1, max_attempts)} attempt(s): {last_error}")
