# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared parsing, prompt-invocation, and DiagnosisReport helpers for Harness^2 operators."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.harness2.library_store import extract_label_free_rollout
from corsi.algorithm.harness2.surface import check_text_for_grader_verdicts, normalize_rel_path
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer

_NOTES_RE = re.compile(r"<notes>(.*?)</notes>", re.DOTALL | re.IGNORECASE)
_WHY_RE = re.compile(r"<why>(.*?)</why>", re.DOTALL | re.IGNORECASE)
_CHOICE_RE = re.compile(r"```choice\s*\n?\s*([A-Za-z0-9_-]+)\s*\n?\s*```", re.DOTALL)
_EDITS_RE = re.compile(r"<edits>(.*?)</edits>", re.DOTALL | re.IGNORECASE)
_EXP_RE = re.compile(r"<experience>(.*?)</experience>", re.DOTALL | re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"```(?:json)?[ \t]*\r?\n?", re.IGNORECASE)
_EDIT_SCHEMA_KEYS = frozenset({"writes", "deletes", "keep_base", "summary"})
_NEGATED_KEEP_BASE_RE = re.compile(r"\b(?:do\s+not|don't|never|not|avoid)\s+keep_base\b", re.IGNORECASE)
_EXPLICIT_KEEP_BASE_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:decision\s*:\s*)?(?:`|\*\*|__)?keep_base(?:`|\*\*|__)?(?:\s*[:.\-—]|$)",
    re.IGNORECASE,
)


def normalize_evidence_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize shared ``max_evidence_chars`` scalar config for Harness^2 operators."""
    normalized = fields(config, {"max_evidence_chars": 24000})
    integer(normalized.get("max_evidence_chars"), "max_evidence_chars", 1000)
    return normalized


def invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str, *, caller: str) -> str:
    """Invoke managed worker/LLM with system+user messages and record input/response artifacts."""
    if ctx.record is None or ctx.llm is None:
        raise ValueError(f"{caller} requires managed model and artifact capabilities")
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


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _is_explicit_keep_base(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if _NEGATED_KEEP_BASE_RE.search(raw):
        return False
    for line in raw.splitlines():
        if _EXPLICIT_KEEP_BASE_LINE_RE.match(line):
            return True
    return False


def _is_edit_payload(obj: Any) -> bool:
    return isinstance(obj, dict) and bool(_EDIT_SCHEMA_KEYS & obj.keys())


def _scan_json_dicts(segment: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    # 1. Try decoding JSON starting right after each opening fence (respects nested ``` inside JSON strings).
    for match in _FENCE_OPEN_RE.finditer(segment):
        pos = match.end()
        while pos < len(segment) and segment[pos].isspace():
            pos += 1
        if pos < len(segment) and segment[pos] == "{":
            try:
                parsed, _ = decoder.raw_decode(segment, pos)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                found.append(parsed)
    # 2. Also scan top-level '{' occurrences via raw_decode to handle unfenced JSON replies.
    idx = 0
    while idx < len(segment):
        brace = segment.find("{", idx)
        if brace == -1:
            break
        try:
            parsed, end = decoder.raw_decode(segment, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        if isinstance(parsed, dict):
            found.append(parsed)
        idx = max(brace + 1, end)
    return found


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    outside_notes = _NOTES_RE.sub("\n", raw).strip()
    for segment in (outside_notes, raw):
        if not segment:
            continue
        objs = _scan_json_dicts(segment)
        edit_objs = [obj for obj in objs if _is_edit_payload(obj)]
        if edit_objs:
            return edit_objs[-1]
    return None


def parse_edit_response(raw_text: str) -> dict[str, Any]:
    """Parse Harness^2 propose/compose/consolidate edit JSON (or KEEP_BASE) reply."""
    notes_match = _NOTES_RE.search(raw_text)
    notes = notes_match.group(1).strip() if notes_match else ""
    parsed = _extract_json_object(raw_text)
    if parsed is None:
        keep_base = _is_explicit_keep_base(notes or raw_text)
        return {
            "mode": "apply_edits" if keep_base else "llm_edit",
            "keep_base": keep_base,
            "notes": notes or raw_text.strip()[:1200],
            "summary": "KEEP_BASE" if keep_base else (notes or raw_text.strip()[:400]),
            "writes": {},
            "deletes": [],
            "parse_error": "" if keep_base else "response did not include a valid JSON edit object",
        }

    keep_base = _parse_bool_flag(parsed.get("keep_base", False))
    raw_writes = parsed.get("writes")
    raw_deletes = parsed.get("deletes")
    writes: dict[str, str] = {}
    if isinstance(raw_writes, Mapping):
        for path, content in raw_writes.items():
            if isinstance(path, str) and path.strip() and isinstance(content, str):
                norm = normalize_rel_path(path)
                if norm:
                    writes[norm] = content
    deletes: list[str] = []
    if isinstance(raw_deletes, list):
        for path in raw_deletes:
            if isinstance(path, str) and path.strip():
                norm = normalize_rel_path(path)
                if norm:
                    deletes.append(norm)

    no_edits = not writes and not deletes
    if no_edits and (keep_base or _is_explicit_keep_base(notes)):
        keep_base = True
    summary = str(parsed.get("summary") or "").strip() or (notes.splitlines()[0] if notes else "Harness^2 revision")
    return {
        "mode": "apply_edits",
        "keep_base": keep_base,
        "notes": notes or summary,
        "summary": summary[:400],
        "writes": writes,
        "deletes": list(dict.fromkeys(deletes)),
        "parse_error": "",
    }


def parse_select_response(raw_text: str, valid_ids: set[str]) -> dict[str, Any]:
    """Parse Harness^2 blind selector ``<why>`` and ```choice block."""
    why_match = _WHY_RE.search(raw_text)
    why = (why_match.group(1).strip() if why_match else "")[:2000]
    choice_match = _CHOICE_RE.search(raw_text)
    if not choice_match:
        return {"ok": False, "chosen_id": "", "why": why, "error": "missing ```choice block in selector reply"}
    chosen_id = choice_match.group(1).strip()
    if chosen_id not in valid_ids:
        return {
            "ok": False,
            "chosen_id": "",
            "why": why,
            "error": f"selector chose {chosen_id!r}, expected one of {sorted(valid_ids)}",
        }
    return {"ok": True, "chosen_id": chosen_id, "why": why, "error": ""}


def parse_reflect_response(raw_text: str) -> dict[str, Any]:
    """Parse Harness^2 reflector ``<edits>`` and ``<experience>`` blocks."""
    edits_blocks = [block.strip() for block in _EDITS_RE.findall(raw_text) if block.strip()]
    edits_text = "\n\n".join(edits_blocks)
    exp_match = _EXP_RE.search(raw_text)
    if not exp_match:
        return {"edits": edits_text, "no_entry": True, "experience": {}}

    fields_map: dict[str, str] = {}
    current_key: str | None = None
    for line in exp_match.group(1).strip().splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            norm_key = re.sub(r"^[-*•\s]+", "", key).strip("`* _").lower()
            if norm_key in ("cue", "lesson", "evidence", "confidence"):
                fields_map[norm_key] = val.strip()
                current_key = norm_key
                continue
        if current_key and line.strip():
            fields_map[current_key] = (fields_map.get(current_key, "") + " " + line.strip()).strip()

    if not all(fields_map.get(k) for k in ("cue", "lesson", "evidence")):
        return {"edits": edits_text, "no_entry": True, "experience": {}}

    if edits_text:
        fields_map["edits"] = edits_text
    return {"edits": edits_text, "no_entry": False, "experience": fields_map}


def decode_parent_files(parent: Any) -> dict[str, str]:
    """Decode UTF-8 text files visible on a ScopeView parent."""
    files = getattr(parent, "files", None) or {}
    out: dict[str, str] = {}
    for path, entry in sorted(files.items()):
        raw = entry.content if hasattr(entry, "content") else entry
        if isinstance(raw, bytes):
            out[path] = raw.decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            out[path] = raw
    return out


def prepare_session_payload(
    parent: Any,
    rollout: Any,
    session: Mapping[str, Any],
    *,
    default_max_evidence_chars: int,
) -> dict[str, Any]:
    """Build mutable session dict with default evidence budget, parent files, and label-free base rollout."""
    payload = {key: value for key, value in session.items() if value is not None}
    payload.setdefault("max_evidence_chars", default_max_evidence_chars)
    if not payload.get("harness_files"):
        payload["harness_files"] = decode_parent_files(parent)
    if not payload.get("base_rollouts") and isinstance(rollout, Mapping) and rollout.get("items"):
        task_id = str(payload.get("task_id") or "")
        payload["base_rollouts"] = [
            extract_label_free_rollout(
                rollout,
                label="base1",
                task_id=task_id,
                max_trace_chars=int(payload.get("max_trace_chars", 4000)),
                max_deliverable_chars=int(payload.get("max_deliverable_chars", 4000)),
            )
        ]
    return payload


def extract_rollout_task_ids(rollout: Any) -> set[str]:
    """Collect task IDs referenced by rollout report (conditions.tasks or items) for DiagnosisReport checks."""
    if not isinstance(rollout, Mapping):
        return set()
    ids: set[str] = set()
    conditions = rollout.get("conditions")
    if isinstance(conditions, Mapping):
        for entry in conditions.get("tasks") or ():
            if isinstance(entry, (list, tuple)) and entry and entry[0]:
                ids.add(str(entry[0]))
    for item in rollout.get("items") or ():
        if isinstance(item, Mapping) and item.get("task_id"):
            ids.add(str(item["task_id"]))
    return ids


def resolve_task_ids(session: Mapping[str, Any], rollout: Any) -> tuple[str, ...]:
    task_id_val = str(session.get("task_id") or "")
    if not task_id_val:
        return ()
    return (task_id_val,) if task_id_val in extract_rollout_task_ids(rollout) else ()


def invoke_checked_prompt(
    mode: str,
    sys_prompt: str,
    user_prompt: str,
    session: Mapping[str, Any],
    ctx: Any,
    *,
    caller: str,
) -> str:
    """Enforce grader-verdict guard when enabled and invoke managed LLM."""
    if bool(session.get("forbid_grader_verdicts", True)):
        check_text_for_grader_verdicts(user_prompt, label=f"harness2-{mode}-context")
    call_tag = str(session.get("call_tag") or f"harness2-{mode}")
    return invoke_text(ctx, call_tag, sys_prompt, user_prompt, caller=caller)


def build_edit_report(
    mode: str,
    parent: Any,
    rollout: Any,
    session: Mapping[str, Any],
    reply: str,
) -> DiagnosisReport:
    """Parse an edit reply and wrap it in a validated DiagnosisReport."""
    parent_id = str(getattr(parent, "snapshot_id", None) or session.get("parent_snapshot_id") or "")
    existing_paths = set((getattr(parent, "files", None) or {}).keys())
    task_ids = resolve_task_ids(session, rollout)
    parsed = parse_edit_response(reply)
    summary = f"[{mode}] {parsed.get('summary', '')}".strip() or f"[{mode}] harness revision"
    raw_touched = set(parsed.get("writes") or ()) | set(parsed.get("deletes") or ())
    touched = tuple(sorted(path for path in raw_touched if path in existing_paths))
    hypothesis = str(parsed.get("notes") or "").strip()[:600] or summary
    findings = (
        DiagnosticFinding(
            observation=summary[:300],
            hypothesis=hypothesis,
            task_ids=task_ids,
            paths=touched,
            components=(mode,),
            insufficient_evidence="",
        ),
    )
    return DiagnosisReport(
        parent_snapshot_id=parent_id,
        summary=summary,
        findings=findings,
        plan=json.dumps(parsed, ensure_ascii=False),
    )
