# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DGM faithful Train-only reflection diagnoser."""

import asyncio
import json
from collections.abc import Mapping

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


def _ancestor_patches_from_state(state, snapshot_id):
    chain = []
    seen = set()
    current = snapshot_id
    while current and current not in seen:
        seen.add(current)
        try:
            rec = state.record(current)
        except KeyError:
            rec = None
        if rec is None:
            break
        parent_id = rec.base_snapshot_id or (rec.parents[0] if rec.parents else None)
        if not parent_id or parent_id == current:
            break
        chain.append((parent_id, current))
        current = parent_id
    chain.reverse()
    patches = []
    for base_id, child_id in chain:
        diff_obj = state.diff(child_id, against=base_id)
        patch = getattr(diff_obj, "patch", "") if diff_obj is not None else ""
        if patch:
            patches.append(patch)
    return tuple(patches)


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
    if ctx.record is None or ctx.llm is None:
        raise ValueError("Managed model and artifact capabilities are required")
    messages = [
        dict(role="system", content=system_message),
        dict(role="user", content=user_message),
    ]
    if callable(getattr(ctx.llm, "invoke", None)):
        response = asyncio.run(ctx.llm.invoke(messages=messages))
        raw = getattr(response, "content", response)
    elif callable(getattr(ctx.llm, "ask", None)):
        raw = ctx.llm.ask(f"{system_message}\n\n{user_message}")
    else:
        raise ValueError("Managed model client must provide invoke() or ask()")
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(name, dict(system=system_message, user=user_message, reply=text))
    return text


def _select_evidence(rollout, entry, max_chars, *, train_inputs=None):
    items = list(rollout.get("items", ()))
    if isinstance(entry, str) and entry and entry not in META_PROMPTS:
        matched = [item for item in items if item.get("task_id") == entry]
        if matched:
            items = matched
    inputs = train_inputs if train_inputs is not None else rollout.get("inputs", {})
    evidence = public_task_evidence(items, inputs)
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

    def run(self, request, ctx):
        parent = request.parent
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        notes = getattr(request, "stage_notes", None) or {}
        train_inputs = getattr(request, "train_inputs", None)
        return self.diagnose(parent, report, ctx, stage_notes=notes, train_inputs=train_inputs)

    def diagnose(self, parent, rollout, ctx, *, stage_notes=None, train_inputs=None):
        notes = dict(stage_notes or {})
        report = rollout or {}
        cfg = ctx.config
        mode = str(notes.get("mode") or cfg.get("mode") or "self_improve")
        raw_max_chars = cfg.get("max_evidence_chars")
        max_chars = self.max_evidence_chars if raw_max_chars is None else int(raw_max_chars)
        raw_attempts = cfg.get("diagnose_max_attempts")
        attempts = self.max_attempts if raw_attempts is None else int(raw_attempts)
        entry = notes.get("entry") if "entry" in notes else cfg.get("entry")
        if mode == "post_improve":
            return self._diagnose_post_improve(
                parent, report, ctx, notes=notes, entry=entry, max_chars=max_chars, attempts=attempts,
                train_inputs=train_inputs,
            )
        return self._diagnose_self_improve(
            parent, report, ctx, notes=notes, entry=entry, max_chars=max_chars, attempts=attempts,
            train_inputs=train_inputs,
        )

    def _diagnose_self_improve(self, parent, rollout, ctx, *, notes, entry, max_chars, attempts, train_inputs=None):
        state = getattr(ctx, "state", None)
        if "ancestor_patches" in notes:
            ancestor_patches = tuple(notes.get("ancestor_patches") or ())
        elif state is not None:
            ancestor_patches = _ancestor_patches_from_state(state, parent.snapshot_id)
        else:
            ancestor_patches = ()
        code_text = _format_code_and_patches(parent, ancestor_patches, max_chars)
        system_msg = DIAGNOSE_SYSTEM_MESSAGE.format(code=code_text)
        inputs = train_inputs if train_inputs is not None else rollout.get("inputs", {})
        if entry in META_PROMPTS:
            user_msg = META_PROMPTS[entry]
        else:
            evidence_text = _select_evidence(rollout, entry, max_chars, train_inputs=inputs)
            task_context = json.dumps(
                inputs.get(entry, {"target_entry": entry}) if isinstance(inputs, Mapping) else {"target_entry": entry},
                ensure_ascii=False,
                indent=2,
            )
            user_msg = DIAGNOSE_PROMPT.format(train_evidence=evidence_text, task_context=task_context)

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
        conditions = rollout.get("conditions") if isinstance(rollout, Mapping) else None
        raw_tasks = conditions.get("tasks") if isinstance(conditions, Mapping) else None
        if raw_tasks is not None:
            available_tasks = {
                task[0] if isinstance(task, (list, tuple)) and task else task
                for task in raw_tasks
            }
        else:
            available_tasks = {
                item.get("task_id")
                for item in rollout.get("items", ())
                if isinstance(item, dict) and item.get("task_id")
            }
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

    def _diagnose_post_improve(self, parent, rollout, ctx, *, notes, entry, max_chars, attempts, train_inputs=None):
        state = getattr(ctx, "state", None)
        code_text = _format_code_and_patches(parent, (), max_chars)
        if "candidate_patch" in notes:
            candidate_patch = str(notes.get("candidate_patch") or "")
        elif state is not None:
            against = notes.get("parent_id")
            diff_obj = state.diff(parent.snapshot_id, against=against) if against else state.diff(parent.snapshot_id)
            candidate_patch = str(getattr(diff_obj, "patch", "") or "")
        else:
            candidate_patch = ""
        if "before_rollout" in notes:
            before_rollout = notes.get("before_rollout") or {}
        elif state is not None and notes.get("before_eval_id"):
            before_rollout = state.train_report(notes["before_eval_id"]) or {}
        else:
            before_rollout = {}
        before_evidence = _select_evidence(before_rollout, entry, max_chars // 2, train_inputs=train_inputs)
        after_evidence = _select_evidence(rollout, entry, max_chars // 2, train_inputs=train_inputs)
        system_msg = POST_IMPROVE_SYSTEM_MESSAGE.format(code=code_text, candidate_patch=candidate_patch)
        user_msg = POST_IMPROVE_PROMPT.format(before_evidence=before_evidence, after_evidence=after_evidence)
        parsed, reply = self._invoke_json_with_retry(ctx, "dgm-post-diagnose", system_msg, user_msg, attempts)
        summary = json.dumps(parsed, ensure_ascii=False) if parsed else str(reply).strip()
        return DiagnosisReport(parent_snapshot_id=parent.snapshot_id, summary=summary, plan=summary)
