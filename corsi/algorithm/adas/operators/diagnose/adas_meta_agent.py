# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADAS Meta Agent diagnose operator with multi-turn self-reflection and error debugging."""

from __future__ import annotations

import json
from typing import Any

from corsi.algorithm.adas.archive import clean_archive_entry, format_archive_for_prompt
from corsi.algorithm.adas.config import PLAN
from corsi.algorithm.adas.prompt_templates import (
    SYSTEM_PROMPT,
    build_debug_prompt,
    build_initial_prompt,
    build_reflection_1_prompt,
    build_reflection_2_prompt,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.file_operations import parse_operations
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer


def _try_parse_dict(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_json_object(reply: Any) -> dict[str, Any] | None:
    if isinstance(reply, dict):
        return reply
    text = str(reply or "").strip()
    if not text:
        return None
    # 1. Try direct JSON parsing first so markdown fences inside string values are never corrupted.
    parsed = _try_parse_dict(text)
    if parsed is not None:
        return parsed
    # 2. Try stripping outer markdown code fences (first opening fence to last closing fence).
    for marker in ("```json", "```"):
        pos = text.find(marker)
        if pos != -1:
            marker_end = pos + len(marker)
            after = text[marker_end:]
            end_fence = after.rfind("```")
            candidate = (after[:end_fence] if end_fence != -1 else after).strip()
            parsed = _try_parse_dict(candidate)
            if parsed is not None:
                return parsed
    # 3. Fallback to outermost JSON object slice.
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        end_pos = end + 1
        return _try_parse_dict(text[start:end_pos])
    return None


def _normalize_operations(parsed: dict[str, Any], editable_paths: tuple[str, ...]) -> list[dict[str, Any]] | None:
    raw_ops = parsed.get("operations")
    if isinstance(raw_ops, list):
        try:
            return parse_operations(json.dumps({"operations": raw_ops}, ensure_ascii=False))
        except Exception:
            return None

    raw_files = parsed.get("files")
    if isinstance(raw_files, dict) and raw_files:
        ops: list[dict[str, Any]] = []
        for path, content in sorted(raw_files.items()):
            if not isinstance(path, str) or not isinstance(content, str):
                return None
            ops.append({"op": "write", "path": path, "content": content})
        try:
            return parse_operations(json.dumps({"operations": ops}, ensure_ascii=False))
        except Exception:
            return None

    raw_code = parsed.get("code")
    if isinstance(raw_code, str) and raw_code.strip() and len(editable_paths) == 1:
        ops = [{"op": "write", "path": editable_paths[0], "content": raw_code}]
        try:
            return parse_operations(json.dumps({"operations": ops}, ensure_ascii=False))
        except Exception:
            return None
    return None


def _normalize_proposal(
    parsed: dict[str, Any] | None,
    editable_paths: tuple[str, ...],
    *,
    fallback_name: str = "",
    fallback_thought: str = "",
) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    operations = _normalize_operations(parsed, editable_paths)
    if operations is None:
        return None
    thought = str(parsed.get("thought") or fallback_thought).strip()
    name = str(parsed.get("name") or fallback_name).strip()
    if not thought or not name:
        return None
    result: dict[str, Any] = {
        "thought": thought,
        "name": name,
        "operations": operations,
    }
    reflection = parsed.get("reflection")
    if isinstance(reflection, str) and reflection.strip():
        result["reflection"] = reflection.strip()
    debug_thought = parsed.get("debug_thought")
    if isinstance(debug_thought, str) and debug_thought.strip():
        result["debug_thought"] = debug_thought.strip()
    return result


def _decode_visible_files(parent: Any) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for path, raw in sorted(parent.files.items()):
        try:
            decoded[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return decoded


def _invoke_turn(ctx: Any, artifact: str, messages: list[dict[str, str]]) -> str:
    if ctx.record is None or (ctx.ask is None and ctx.model is None):
        raise ValueError("Managed model and artifact capabilities are required")
    ctx.record(f"{artifact}-input", {"messages": messages})
    if ctx.model is not None:
        text, _ = invoke_worker(
            ctx,
            f"{artifact}-response",
            messages=messages,
            error_artifact=f"{artifact}-error",
        )
        return text
    joined = "\n\n".join(f"[{msg.get('role', 'user')}]\n{msg.get('content', '')}" for msg in messages)
    reply = ctx.ask(joined)
    text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    ctx.record(f"{artifact}-response", {"content": text})
    return text


def _invoke_proposal_with_retries(
    ctx: Any,
    base_artifact: str,
    messages: list[dict[str, str]],
    editable_paths: tuple[str, ...],
    *,
    max_retries: int,
    fallback_name: str = "",
    fallback_thought: str = "",
) -> tuple[dict[str, Any] | None, str]:
    attempt_messages = list(messages)
    last_reply = ""
    for retry in range(max_retries):
        artifact = base_artifact if retry == 0 else f"{base_artifact}-retry-{retry}"
        last_reply = _invoke_turn(ctx, artifact, attempt_messages)
        parsed = _extract_json_object(last_reply)
        normalized = _normalize_proposal(
            parsed,
            editable_paths,
            fallback_name=fallback_name,
            fallback_thought=fallback_thought,
        )
        if normalized is not None:
            return normalized, last_reply
        reminder = (
            "Your previous response was not a valid JSON object matching the required schema. "
            'Return ONLY a well-formed JSON object containing non-empty "thought", "name", and valid "operations" '
            '(each operation must have "op" in {"write","replace","delete"} and a valid "path").'
        )
        attempt_messages = [
            *messages,
            {"role": "assistant", "content": last_reply},
            {"role": "user", "content": reminder},
        ]
    return None, last_reply


def _proposal_summary_json(proposal: dict[str, Any], messages: list[dict[str, str]], mode: str) -> str:
    payload = {
        "schema": PLAN,
        "mode": mode,
        "name": proposal.get("name", ""),
        "thought": proposal.get("thought", ""),
        "operations": proposal.get("operations", []),
        "reflection": proposal.get("reflection", ""),
        "debug_thought": proposal.get("debug_thought", ""),
        "messages": messages,
    }
    return json.dumps(payload, ensure_ascii=False)


class ADASMetaAgent(DiagnoseOperator):
    """Meta Agent proposing, self-reflecting, and debugging agentic architectures in code."""

    provided_plan_formats = (PLAN,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(max_evidence_chars=60000, proposal_max_retries=3, reflection_rounds=2, edit_budget=None),
        )
        integer(result["max_evidence_chars"], "max_evidence_chars", 500)
        integer(result["proposal_max_retries"], "proposal_max_retries", 1)
        integer(result["reflection_rounds"], "reflection_rounds", 0)
        if result["edit_budget"] is not None:
            integer(result["edit_budget"], "edit_budget", 1)
        return result

    def __init__(self, max_evidence_chars=60000, proposal_max_retries=3, reflection_rounds=2, edit_budget=None):
        self.max_evidence_chars = max_evidence_chars
        self.proposal_max_retries = proposal_max_retries
        self.reflection_rounds = reflection_rounds
        self.edit_budget = edit_budget

    def diagnose(self, parent, rollout, ctx):
        adas = ctx.inputs.get("adas") or {}
        mode = str(adas.get("mode") or "propose")
        editable_paths = tuple(adas.get("editable_paths") or sorted(parent.files))
        raw_retries = adas.get("proposal_max_retries")
        max_retries = int(self.proposal_max_retries if raw_retries is None else raw_retries)
        if mode == "debug":
            return self._diagnose_debug(parent, ctx, adas, editable_paths, max_retries)
        return self._diagnose_propose(parent, ctx, adas, editable_paths, max_retries)

    def _diagnose_propose(
        self,
        parent: Any,
        ctx: Any,
        adas: dict[str, Any],
        editable_paths: tuple[str, ...],
        max_retries: int,
    ) -> DiagnosisReport:
        raw_chars = adas.get("max_evidence_chars")
        max_chars = int(self.max_evidence_chars if raw_chars is None else raw_chars)
        raw_refl = adas.get("reflection_rounds")
        reflection_rounds = int(self.reflection_rounds if raw_refl is None else raw_refl)
        archive = list(adas.get("archive") or ())
        visible_files = _decode_visible_files(parent)

        editable_chars = sum(len(visible_files.get(path, "")) + 80 for path in editable_paths if path in visible_files)
        min_workspace = min(editable_chars + 1024, max(1000, int(max_chars * 0.75)))
        workspace_budget = max(1000, int(max_chars * 0.4), min_workspace)
        archive_budget = max(1000, max_chars - workspace_budget)
        archive_json = format_archive_for_prompt(archive, archive_budget)
        raw_edit_budget = adas.get("edit_budget")
        edit_budget = self.edit_budget if raw_edit_budget is None else raw_edit_budget

        initial_prompt = build_initial_prompt(
            objective=str(adas.get("objective") or "Improve reusable task solving."),
            domain_description=str(adas.get("domain_description") or ""),
            example_tasks=list(adas.get("example_tasks") or ()),
            visible_files=visible_files,
            editable_paths=editable_paths,
            archive_json=archive_json,
            include_reference_patterns=bool(adas.get("include_reference_patterns", True)),
            primary_metric=str(adas.get("primary_metric") or "score"),
            direction=str(adas.get("direction") or "maximize"),
            max_workspace_chars=workspace_budget,
            edit_budget=edit_budget,
        )
        msg_list: list[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": initial_prompt},
        ]

        proposal, _ = _invoke_proposal_with_retries(
            ctx,
            "adas-propose",
            msg_list,
            editable_paths,
            max_retries=max_retries,
        )
        if proposal is None:
            raise InvalidOperatorOutput("ADAS Meta Agent failed to produce a valid JSON proposal")

        reflections: list[str] = []
        previous_agent = clean_archive_entry(archive[-1]) if int(adas.get("generation") or 1) > 1 and archive else None

        for round_idx in range(1, reflection_rounds + 1):
            msg_list.append({"role": "assistant", "content": json.dumps(proposal, ensure_ascii=False)})
            reflect_prompt = (
                build_reflection_1_prompt(previous_agent) if round_idx == 1 else build_reflection_2_prompt()
            )
            msg_list.append({"role": "user", "content": reflect_prompt})
            try:
                revised, _ = _invoke_proposal_with_retries(
                    ctx,
                    f"adas-reflect-{round_idx}",
                    msg_list,
                    editable_paths,
                    max_retries=max_retries,
                    fallback_name=proposal.get("name", ""),
                    fallback_thought=proposal.get("thought", ""),
                )
            except InvalidOperatorOutput as exc:
                ctx.record(
                    f"adas-reflect-{round_idx}-fallback",
                    {"round": round_idx, "reason": str(exc)},
                )
                msg_list = msg_list[:-2]
                break
            if revised is None:
                # Roll back failed reflection prompt turn and retain last valid proposal.
                msg_list = msg_list[:-2]
                break
            if revised.get("reflection"):
                reflections.append(str(revised["reflection"]))
            proposal = revised

        msg_list.append({"role": "assistant", "content": json.dumps(proposal, ensure_ascii=False)})
        ctx.record(
            "adas-meta-proposal",
            {
                "mode": "propose",
                "name": proposal.get("name", ""),
                "thought": proposal.get("thought", ""),
                "reflection_rounds_completed": len(reflections),
                "operation_count": len(proposal.get("operations", ())),
            },
        )
        return self._build_report(parent, proposal, msg_list, "propose", editable_paths)

    def _diagnose_debug(
        self,
        parent: Any,
        ctx: Any,
        adas: dict[str, Any],
        editable_paths: tuple[str, ...],
        max_retries: int,
    ) -> DiagnosisReport:
        saved_messages = list(adas.get("messages") or ())
        last_proposal = adas.get("last_proposal") or {}
        error_message = str(adas.get("error_message") or "Evaluation error occurred.")
        if not saved_messages:
            saved_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        if not saved_messages or saved_messages[-1].get("role") != "assistant":
            saved_messages.append({"role": "assistant", "content": json.dumps(last_proposal, ensure_ascii=False)})
        saved_messages.append({"role": "user", "content": build_debug_prompt(error_message)})

        repaired, _ = _invoke_proposal_with_retries(
            ctx,
            "adas-debug",
            saved_messages,
            editable_paths,
            max_retries=max_retries,
            fallback_name=str(last_proposal.get("name") or ""),
            fallback_thought=str(last_proposal.get("thought") or ""),
        )
        if repaired is None:
            raise InvalidOperatorOutput("ADAS Meta Agent failed to produce a valid debug fix JSON")

        saved_messages.append({"role": "assistant", "content": json.dumps(repaired, ensure_ascii=False)})
        ctx.record(
            "adas-meta-proposal",
            {
                "mode": "debug",
                "name": repaired.get("name", ""),
                "thought": repaired.get("thought", ""),
                "debug_thought": repaired.get("debug_thought", ""),
                "operation_count": len(repaired.get("operations", ())),
            },
        )
        return self._build_report(parent, repaired, saved_messages, "debug", editable_paths)

    @staticmethod
    def _build_report(
        parent: Any,
        proposal: dict[str, Any],
        messages: list[dict[str, str]],
        mode: str,
        editable_paths: tuple[str, ...],
    ) -> DiagnosisReport:
        summary = _proposal_summary_json(proposal, messages, mode)
        finding = DiagnosticFinding(
            observation=f"ADAS {mode}: {proposal.get('name', 'unnamed')}",
            hypothesis=str(proposal.get("thought") or proposal.get("name") or "ADAS proposal"),
            task_ids=(),
            paths=tuple(sorted(path for path in editable_paths if path in parent.files)),
            components=(),
            insufficient_evidence="",
        )
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            findings=(finding,),
            plan=PLAN,
        )
