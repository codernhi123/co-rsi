# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DGM faithful Train-only reflection diagnoser."""

import asyncio
import json

from corsi.algorithm.dgm.prompt_templates import (
    DIAGNOSE_PROMPT,
    DIAGNOSE_SYSTEM_MESSAGE,
    META_PROMPTS,
    POST_IMPROVE_PROMPT,
    POST_IMPROVE_SYSTEM_MESSAGE,
    PROBLEM_DESCRIPTION_TEMPLATE,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.operator.shared.evidence import bounded_evidence, public_task_evidence
from corsi.substrate.configuration import fields, integer


def _format_code_and_patches(parent, ancestor_patches, max_chars):
    """Mirror DGM's get_current_code: visible workspace files followed by ancestor patch history."""
    sections = []
    used = 0
    for path in sorted(parent.files):
        raw = parent.files[path]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        block = f"# {path}\n{text}"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n[truncated]"
        sections.append(block)
        used += len(block)

    for index, patch_text in enumerate(ancestor_patches or (), start=1):
        remaining = max_chars - used
        if remaining <= 0:
            break
        block = f"# Ancestor Patch {index}\n{patch_text}"
        if len(block) > remaining:
            block = block[:remaining] + "\n[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections)


def _parse_json_reply(reply):
    if isinstance(reply, dict):
        return reply
    text = str(reply).strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _invoke_messages(ctx, name, system_message, user_message):
    if ctx.record is None or (ctx.ask is None and ctx.model is None):
        raise ValueError("Managed model and artifact capabilities are required")
    messages = [
        dict(role="system", content=system_message),
        dict(role="user", content=user_message),
    ]
    if ctx.ask is not None:
        raw = ctx.ask(f"{system_message}\n\n{user_message}")
    else:
        response = asyncio.run(ctx.model.invoke(messages=messages))
        raw = getattr(response, "content", response)
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(name, dict(system=system_message, user=user_message, reply=text))
    return text


def _select_evidence(rollout, entry, max_chars):
    items = list(rollout.get("items", ()))
    if isinstance(entry, str) and entry and entry not in META_PROMPTS:
        matched = [item for item in items if item.get("task_id") == entry]
        if matched:
            items = matched
    evidence = public_task_evidence(items, rollout.get("inputs", {}))
    bounded = bounded_evidence(evidence, max_chars, marker="[truncated; full evidence retained in train rollout]")
    return json.dumps(bounded, ensure_ascii=False, indent=2)


class DGMDiagnose(DiagnoseOperator):
    """Reflect on a selected DGM archive parent (or post-improve comparison) using faithful DGM prompts."""

    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(max_evidence_chars=30000, max_attempts=3))
        integer(result["max_evidence_chars"], "max_evidence_chars", 1)
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_evidence_chars=30000, max_attempts=3):
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    @staticmethod
    def _invoke_json_with_retry(ctx, name, system_msg, user_msg, max_attempts):
        last_reply = ""
        for idx in range(max_attempts):
            call_name = name if idx == 0 else f"{name}-retry-{idx}"
            last_reply = _invoke_messages(ctx, call_name, system_msg, user_msg)
            parsed = _parse_json_reply(last_reply)
            if parsed is not None:
                return parsed, last_reply
        return None, last_reply

    def diagnose(self, parent, rollout, ctx):
        dgm = ctx.inputs.get("dgm", {})
        mode = dgm.get("mode", "self_improve")
        max_chars = dgm.get("max_evidence_chars", self.max_evidence_chars)
        if mode == "post_improve":
            return self._diagnose_post_improve(parent, rollout, ctx, dgm, max_chars)
        return self._diagnose_self_improve(parent, rollout, ctx, dgm, max_chars)

    def _diagnose_self_improve(self, parent, rollout, ctx, dgm, max_chars):
        entry = dgm.get("entry")
        code_text = _format_code_and_patches(parent, dgm.get("ancestor_patches"), max_chars)
        system_msg = DIAGNOSE_SYSTEM_MESSAGE.format(code=code_text)
        if entry in META_PROMPTS:
            user_msg = META_PROMPTS[entry]
        else:
            evidence_text = _select_evidence(rollout, entry, max_chars)
            task_context = json.dumps(
                rollout.get("inputs", {}).get(entry, {"target_entry": entry}),
                ensure_ascii=False,
                indent=2,
            )
            user_msg = DIAGNOSE_PROMPT.format(train_evidence=evidence_text, task_context=task_context)

        attempts = dgm.get("diagnose_max_attempts", self.max_attempts)
        parsed, reply = self._invoke_json_with_retry(ctx, "dgm-diagnose", system_msg, user_msg, attempts)
        if not parsed:
            summary = str(reply).strip() or "DGM reflection produced an unstructured proposal."
            return DiagnosisReport(parent_snapshot_id=parent.snapshot_id, summary=summary, plan=summary)

        proposal = str(parsed.get("improvement_proposal") or "").strip()
        suggestion = str(parsed.get("implementation_suggestion") or "").strip()
        problem_desc = str(parsed.get("problem_description") or "").strip()
        log_summary = str(parsed.get("log_summarization") or "").strip()
        if suggestion or problem_desc:
            plan_text = PROBLEM_DESCRIPTION_TEMPLATE.format(
                implementation_suggestion=suggestion,
                problem_description=problem_desc,
            ).strip()
        else:
            plan_text = proposal or json.dumps(parsed, ensure_ascii=False)
        summary = f"{proposal}\n\n{plan_text}".strip() if proposal else plan_text
        available_tasks = {item.get("task_id") for item in rollout.get("items", ()) if isinstance(item, dict)}
        task_ids = (
            (entry,)
            if isinstance(entry, str) and entry and entry not in META_PROMPTS and entry in available_tasks
            else ()
        )
        findings = ()
        if log_summary or proposal:
            findings = (
                DiagnosticFinding(
                    observation=log_summary or proposal,
                    hypothesis=proposal or suggestion,
                    task_ids=task_ids,
                    paths=tuple(sorted(parent.files)),
                    components=(),
                    insufficient_evidence="",
                ),
            )
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            findings=findings,
            plan=plan_text,
        )

    def _diagnose_post_improve(self, parent, rollout, ctx, dgm, max_chars):
        entry = dgm.get("entry")
        code_text = _format_code_and_patches(parent, (), max_chars)
        candidate_patch = str(dgm.get("candidate_patch") or "")
        before_evidence = _select_evidence(dgm.get("before_rollout") or {}, entry, max_chars // 2)
        after_evidence = _select_evidence(rollout, entry, max_chars // 2)
        system_msg = POST_IMPROVE_SYSTEM_MESSAGE.format(code=code_text, candidate_patch=candidate_patch)
        user_msg = POST_IMPROVE_PROMPT.format(before_evidence=before_evidence, after_evidence=after_evidence)
        attempts = dgm.get("diagnose_max_attempts", self.max_attempts)
        parsed, reply = self._invoke_json_with_retry(ctx, "dgm-post-diagnose", system_msg, user_msg, attempts)
        summary = json.dumps(parsed, ensure_ascii=False) if parsed else str(reply).strip()
        return DiagnosisReport(parent_snapshot_id=parent.snapshot_id, summary=summary, plan=summary)
