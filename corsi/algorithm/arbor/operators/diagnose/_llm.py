# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared LLM invocation and formatting helpers for Arbor diagnose/readonly operators."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.orchestration.worker_capability import invoke_worker


def format_visible_files(parent: Any, max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    for path in sorted(parent.files):
        raw = parent.files[path]
        if hasattr(raw, "content"):
            raw = raw.content
        try:
            text = raw.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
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
    text = str(reply or "").strip()
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    candidates = [*reversed(fenced), text]
    for candidate in candidates:
        chunk = candidate.strip()
        try:
            parsed = json.loads(chunk)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            start = chunk.find("{")
            end = chunk.rfind("}")
            if start != -1 and end > start:
                try:
                    stop = end + 1
                    parsed = json.loads(chunk[start:stop])
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return None


def invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or ctx.llm is None:
        raise ValueError("Managed model and artifact capabilities are required")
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


def invoke_json_with_retry(
    ctx: Any,
    name: str,
    system_prompt: str,
    user_message: str,
    max_attempts: int,
) -> tuple[dict[str, Any] | None, str]:
    last_reply = ""
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + "\n\n[FORMAT REMINDER] Your previous reply could not be parsed as a JSON object. "
                "Return ONLY raw valid JSON matching the required schema."
            )
        )
        last_reply = invoke_text(ctx, call_name, system_prompt, prompt)
        parsed = parse_json_object(last_reply)
        if parsed is not None:
            return parsed, last_reply
    return None, last_reply
