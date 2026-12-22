# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Improver DiagnoseOperator: Propose, Compose, Blind Select, Reflect, and Consolidate."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer
from library.algorithms.harness2 import prompt_templates
from library.algorithms.harness2.library_store import extract_label_free_rollout
from library.algorithms.harness2.surface import check_text_for_grader_verdicts, normalize_rel_path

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
_VALID_MODES = frozenset({"propose", "compose", "select", "reflect", "consolidate"})


def _invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or (ctx.model is None and ctx.ask is None):
        raise ValueError("Harness2Improver requires managed model and artifact capabilities")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    ctx.record(f"{name}-input", {"messages": messages})
    if ctx.model is not None:
        output, _ = invoke_worker(
            ctx,
            f"{name}-response",
            messages=messages,
            error_artifact=f"{name}-error",
        )
        return str(output)
    raw = ctx.ask(f"{system_prompt}\n\n{user_message}")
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


def _parse_edit_response(raw_text: str) -> dict[str, Any]:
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


def _parse_select_response(raw_text: str, valid_ids: set[str]) -> dict[str, Any]:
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


def _parse_reflect_response(raw_text: str) -> dict[str, Any]:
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


def _decode_parent_files(parent: Any) -> dict[str, str]:
    files = getattr(parent, "files", None) or {}
    out: dict[str, str] = {}
    for path, entry in sorted(files.items()):
        raw = entry.content if hasattr(entry, "content") else entry
        if isinstance(raw, bytes):
            out[path] = raw.decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            out[path] = raw
    return out


class Harness2Improver(DiagnoseOperator):
    """Managed DiagnoseOperator serving all Harness^2 LLM roles without grader scores."""

    implementation_dependencies = (
        prompt_templates,
        extract_label_free_rollout,
        check_text_for_grader_verdicts,
        normalize_rel_path,
    )
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None, *, base_dir: Any) -> dict[str, Any]:
        del base_dir
        normalized = fields(config, {"max_evidence_chars": 24000})
        integer(normalized.get("max_evidence_chars"), "max_evidence_chars", 1000)
        return normalized

    def __init__(self, *, max_evidence_chars: int = 24000):
        self.max_evidence_chars = int(max_evidence_chars)

    def diagnose(self, parent: Any, rollout: Any, ctx: Any) -> DiagnosisReport:
        inputs = getattr(ctx, "inputs", None) or {}
        raw_session = inputs.get("harness2_session")
        session = dict(raw_session) if isinstance(raw_session, Mapping) else {}
        mode = str(session.get("mode") or "propose").strip().lower()
        if mode not in _VALID_MODES:
            raise ValueError(f"Unknown Harness2 session mode: {mode!r}")

        session.setdefault("max_evidence_chars", self.max_evidence_chars)
        if not session.get("harness_files"):
            session["harness_files"] = _decode_parent_files(parent)
        if not session.get("base_rollouts") and isinstance(rollout, Mapping) and rollout.get("items"):
            task_id = str(session.get("task_id") or "")
            session["base_rollouts"] = [
                extract_label_free_rollout(
                    rollout,
                    label="base1",
                    task_id=task_id,
                    max_trace_chars=int(session.get("max_trace_chars", 4000)),
                    max_deliverable_chars=int(session.get("max_deliverable_chars", 4000)),
                )
            ]

        if mode == "propose":
            sys_prompt, user_prompt = prompt_templates.build_propose_prompt(session)
        elif mode == "compose":
            sys_prompt, user_prompt = prompt_templates.build_compose_prompt(session)
        elif mode == "select":
            sys_prompt, user_prompt = prompt_templates.build_select_prompt(session)
        elif mode == "reflect":
            sys_prompt, user_prompt = prompt_templates.build_reflect_prompt(session)
        else:
            sys_prompt, user_prompt = prompt_templates.build_consolidate_prompt(session)

        if bool(session.get("forbid_grader_verdicts", True)):
            check_text_for_grader_verdicts(user_prompt, label=f"harness2-{mode}-context")

        call_tag = str(session.get("call_tag") or f"harness2-{mode}")
        reply = _invoke_text(ctx, call_tag, sys_prompt, user_prompt)
        parent_id = str(getattr(parent, "snapshot_id", None) or session.get("parent_snapshot_id") or "")
        existing_paths = set((getattr(parent, "files", None) or {}).keys())
        rollout_task_ids = {
            str(item.get("task_id") or "")
            for item in (rollout.get("items") or () if isinstance(rollout, Mapping) else ())
            if isinstance(item, Mapping) and item.get("task_id")
        }
        task_id_val = str(session.get("task_id") or "")
        task_ids = (task_id_val,) if (task_id_val and task_id_val in rollout_task_ids) else ()

        if mode in ("propose", "compose", "consolidate"):
            parsed = _parse_edit_response(reply)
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

        if mode == "select":
            valid_ids = set((session.get("candidates") or {}).keys())
            parsed_sel = _parse_select_response(reply, valid_ids)
            summary = (
                f"[select] chosen={parsed_sel.get('chosen_id')}"
                if parsed_sel.get("ok")
                else f"[select] failed: {parsed_sel.get('error')}"
            )
            finding = DiagnosticFinding(
                observation=summary,
                hypothesis=str(parsed_sel.get("why") or "").strip() or summary,
                task_ids=task_ids,
                paths=(),
                components=("select",),
                insufficient_evidence="",
            )
            return DiagnosisReport(
                parent_snapshot_id=parent_id,
                summary=summary,
                findings=(finding,),
                plan=json.dumps(parsed_sel, ensure_ascii=False),
            )

        parsed_ref = _parse_reflect_response(reply)
        summary = (
            "[reflect] NO_ENTRY"
            if parsed_ref.get("no_entry")
            else f"[reflect] lesson={str((parsed_ref.get('experience') or {}).get('cue', ''))[:200]}"
        )
        finding = DiagnosticFinding(
            observation=summary,
            hypothesis=str(parsed_ref.get("edits") or "").strip()[:600] or summary,
            task_ids=task_ids,
            paths=(),
            components=("reflect",),
            insufficient_evidence="NO_ENTRY" if parsed_ref.get("no_entry") else "",
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            findings=(finding,),
            plan=json.dumps(parsed_ref, ensure_ascii=False),
        )
