# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared parsing, formatting, and LLM-invocation helpers for ModularRSI operators."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.algorithm.modular_rsi.state import PARSE_FAILED, PARSE_OK, PARSE_SALVAGED
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer

CONTRAST_TAG_RE = re.compile(r"<contrast_finding>\s*(.*?)\s*</contrast_finding>", re.DOTALL | re.IGNORECASE)
ROUTING_TAG_RE = re.compile(r"<routing>\s*(.*?)\s*</routing>", re.DOTALL | re.IGNORECASE)
_REVIEW_TAG_RE = re.compile(r"<review_verdict\b([^>]*)/?>", re.DOTALL | re.IGNORECASE)
_ATTR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"]*)"')
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$", re.MULTILINE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_FIELD_ANCHOR_RE = re.compile(r'(?:^|[{,\n])\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*:', re.MULTILINE)
_FINDING_FIELDS: frozenset[str] = frozenset(
    {
        "task",
        "is_culprit",
        "locked_module",
        "divergence",
        "would_change_outcome",
        "fixable_now",
        "suggested_change",
        "other_module",
        "gap",
    }
)
_ECHO_MARKERS: tuple[str, ...] = ("<true | false>", "<accept | reject>", "<none | proposal | implementation>")


def normalize_analyzer_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize shared ``max_evidence_chars`` and ``max_attempts`` config fields."""
    result = fields(config, dict(max_evidence_chars=24000, max_attempts=3))
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_attempts"], "max_attempts", 1)
    return result


def normalize_attempts_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize shared ``max_attempts`` config field."""
    result = fields(config, dict(max_attempts=3))
    integer(result["max_attempts"], "max_attempts", 1)
    return result


def effective_max_attempts(raw: Any, ctx: Any, default: int) -> int:
    if raw is not None:
        return int(raw)
    ctx_cfg = getattr(ctx, "config", None) or {}
    if ctx_cfg.get("max_attempts") is not None:
        return int(ctx_cfg["max_attempts"])
    return int(default)


def effective_evidence_chars(raw: Any, ctx: Any, default: int) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 500:
        return raw
    ctx_cfg = getattr(ctx, "config", None) or {}
    cfg_val = ctx_cfg.get("max_evidence_chars")
    if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val >= 500:
        return cfg_val
    return int(default)


def is_placeholder_echo(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    if not lowered:
        return False
    if lowered in _ECHO_MARKERS:
        return True
    return "|" in lowered and lowered.startswith("<") and lowered.endswith(">")


def _strip_fences(raw: str) -> str:
    return _FENCE_RE.sub("", raw.strip()).strip()


def _extract_tagged_block(text: str, pattern: re.Pattern[str]) -> str | None:
    matches = pattern.findall(text)
    if not matches:
        return None
    return _strip_fences(matches[-1])


def _decode_first_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    pos = text.find("{")
    if pos == -1:
        return None
    try:
        obj, _ = decoder.raw_decode(text, pos)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _repair_json_syntax(text: str) -> str:
    """Fix trailing commas and literal newlines inside double-quoted segments."""
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", text.strip())
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in cleaned:
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return "".join(out)


def _decode_field_fragment(fragment: str) -> Any:
    """Decode one recovered field value fragment via stdlib JSONDecoder with string fallback."""
    piece = fragment.strip().rstrip(",").strip()
    if not piece:
        return ""
    decoder = json.JSONDecoder()
    try:
        val, end_idx = decoder.raw_decode(piece)
    except json.JSONDecodeError:
        val = None
        end_idx = 0
    else:
        tail = piece[end_idx:].strip()
        if not tail or tail in (",", "}", "},"):
            return val

    low = piece.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if piece.startswith('"'):
        inner = piece[1:]
        if inner.endswith('"'):
            inner = inner[:-1]
        return inner.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
    return piece


def _recover_finding_fields(text: str) -> dict[str, Any] | None:
    """Recover known contrast-finding fields from malformed JSON using schema anchors."""
    anchors = [match for match in _FIELD_ANCHOR_RE.finditer(text) if match.group(1) in _FINDING_FIELDS]
    if not anchors:
        return None
    recovered: dict[str, Any] = {}
    for idx, match in enumerate(anchors):
        field_name = match.group(1)
        if field_name in recovered:
            continue
        val_start = match.end()
        if idx + 1 < len(anchors):
            next_start = anchors[idx + 1].start()
            raw_fragment = text[val_start:next_start]
        else:
            tail = text[val_start:].rstrip()
            if tail.endswith("}"):
                tail = tail[:-1]
            raw_fragment = tail
        recovered[field_name] = _decode_field_fragment(raw_fragment)
    return recovered if isinstance(recovered.get("is_culprit"), bool) else None


def parse_finding_json(raw_text: str) -> tuple[dict[str, Any] | None, str]:
    """Parse <contrast_finding> (or raw JSON) with clean-room syntax repair and field recovery."""
    tagged = _extract_tagged_block(raw_text, CONTRAST_TAG_RE)
    candidate = tagged if tagged is not None else _strip_fences(raw_text)
    if not candidate:
        return None, PARSE_FAILED

    try:
        parsed = json.loads(candidate)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("is_culprit"), bool):
        return parsed, PARSE_OK

    decoded = _decode_first_object(candidate)
    if isinstance(decoded, dict) and isinstance(decoded.get("is_culprit"), bool):
        return decoded, PARSE_OK

    repaired_obj = _decode_first_object(_repair_json_syntax(candidate))
    if isinstance(repaired_obj, dict) and isinstance(repaired_obj.get("is_culprit"), bool):
        return repaired_obj, PARSE_SALVAGED

    recovered = _recover_finding_fields(candidate)
    if recovered is not None:
        return recovered, PARSE_SALVAGED
    return None, PARSE_FAILED


def parse_json_object(raw_text: str, tag_re: re.Pattern[str] | None = None) -> dict[str, Any] | None:
    """Extract and parse a JSON object from optional XML tag block or fenced text."""
    candidate = _extract_tagged_block(raw_text, tag_re) if tag_re is not None else None
    if candidate is None:
        candidate = _strip_fences(raw_text)
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        stop = end + 1
        try:
            parsed = json.loads(candidate[start:stop])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return None
    return None


def parse_review_verdict(raw_text: str) -> dict[str, str] | None:
    """Parse and validate a review verdict from either JSON or <review_verdict .../> XML tag."""
    payload = parse_json_object(raw_text)
    if payload is None:
        match = _REVIEW_TAG_RE.search(raw_text or "")
        if match is not None:
            attrs = dict(_ATTR_RE.findall(match.group(1)))
            if attrs:
                payload = attrs
    if not isinstance(payload, dict):
        return None
    decision = str(payload.get("decision") or "").strip().lower()
    reject_class = str(payload.get("reject_class") or "").strip().lower()
    reason = str(payload.get("reason") or "").strip()
    repair_brief = str(payload.get("repair_brief") or "").strip()

    if decision not in ("accept", "reject"):
        return None
    if not reason:
        return None
    if decision == "accept":
        if reject_class not in ("", "none"):
            return None
        return {"decision": "accept", "reject_class": "none", "reason": reason, "repair_brief": ""}
    if reject_class not in ("proposal", "implementation"):
        return None
    return {
        "decision": "reject",
        "reject_class": reject_class,
        "reason": reason,
        "repair_brief": repair_brief,
    }


def format_text_files(files_map: dict[str, str], max_chars: int) -> str:
    """Render UTF-8 module files into markdown sections within ``max_chars``."""
    sections: list[str] = []
    used = 0
    for path, content in sorted(files_map.items()):
        block = f"### {path}\n```\n{content}\n```"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no UTF-8 module files)"


def format_visible_files(parent: Any, max_chars: int, *, allowed_paths: list[str] | None = None) -> str:
    """Render UTF-8 files from ``parent.files`` filtered by ``allowed_paths``."""
    allowed_set = set(allowed_paths) if allowed_paths else None
    decoded: dict[str, str] = {}
    for path, raw in sorted(parent.files.items()):
        if allowed_set is not None and path not in allowed_set:
            continue
        try:
            decoded[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return format_text_files(decoded, max_chars)


def invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str) -> str:
    """Invoke managed worker/LLM with system+user messages and record input/response artifacts."""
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
