# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HyperAgents (DGM-H) self-referential meta diagnoser."""

import asyncio
import json

from corsi.algorithm.hyperagents.prompt_templates import (
    INITIAL_META_AGENT_INSTRUCTION,
    META_AGENT_SYSTEM_TEMPLATE,
    META_AGENT_USER_TEMPLATE,
    METACOGNITIVE_RULES_FIXED_META,
    METACOGNITIVE_RULES_SELFIMPROVE,
    SYSTEM_OVERVIEW,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.operator.shared.evidence import bounded_evidence, public_task_evidence
from corsi.substrate.configuration import fields, integer


def _format_code_and_patches(parent, ancestor_patches, max_chars, *, exclude_paths=()):
    excluded = set(exclude_paths)
    sections = []
    used = 0
    for path in sorted(parent.files):
        if path in excluded:
            continue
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


def _extract_meta_agent_strategy(parent, meta_paths, *, fixed_meta_files=None, repo_path="./"):
    """Load the active Meta Agent instructions/memory from the parent (or fixed root in no_selfimprove)."""
    source = fixed_meta_files if fixed_meta_files is not None else parent.files
    blocks = []
    for path in meta_paths:
        raw = source.get(path)
        if raw is None:
            continue
        try:
            text = raw.decode("utf-8").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        except UnicodeDecodeError:
            continue
        if text:
            blocks.append(f"## {path}\n{text}")
    if blocks:
        return "\n\n".join(blocks)
    return INITIAL_META_AGENT_INSTRUCTION.format(repo_path=repo_path)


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


def _format_archive_summary(archive_summary, max_chars):
    text = json.dumps(archive_summary or [], ensure_ascii=False, indent=2)
    if len(text) > max_chars:
        return text[:max_chars] + "\n[truncated]"
    return text


def _format_train_evidence(rollout, max_chars):
    items = list(rollout.get("items", ()))
    evidence = public_task_evidence(items, rollout.get("inputs", {}))
    bounded = bounded_evidence(
        evidence, max_chars, marker="[truncated; full evidence retained in train rollout]"
    )
    return json.dumps(bounded, ensure_ascii=False, indent=2)


class HyperAgentsMetaDiagnose(DiagnoseOperator):
    """Self-referential Meta Agent reflection operator for HyperAgents (DGM-H)."""

    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                max_evidence_chars=30000,
                max_attempts=3,
                meta_agent_paths=("prompts/meta_agent.md",),
            ),
        )
        integer(result["max_evidence_chars"], "max_evidence_chars", 1)
        integer(result["max_attempts"], "max_attempts", 1)
        if isinstance(result["meta_agent_paths"], str):
            result["meta_agent_paths"] = [result["meta_agent_paths"]]
        elif isinstance(result["meta_agent_paths"], tuple):
            result["meta_agent_paths"] = list(result["meta_agent_paths"])
        elif not isinstance(result["meta_agent_paths"], list):
            raise ValueError("meta_agent_paths must be a string or list of paths")
        return result

    def __init__(self, max_evidence_chars=30000, max_attempts=3, meta_agent_paths=("prompts/meta_agent.md",)):
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts
        self.meta_agent_paths = list(meta_agent_paths)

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
        ha = ctx.inputs.get("hyperagents", {})
        max_chars = int(ha.get("max_evidence_chars", self.max_evidence_chars))
        meta_paths = list(ha.get("meta_agent_paths") or self.meta_agent_paths)
        run_baseline = ha.get("run_baseline")
        iterations_left = ha.get("iterations_left", 0)
        repo_path = str(ha.get("repo_path") or "./")
        fixed_meta_files = ha.get("fixed_meta_files") if run_baseline == "no_selfimprove" else None
        reset_meta_first_gen = bool(ha.get("reset_meta_agent")) and ha.get("gen_id") == 1
        reset_task_first_gen = bool(ha.get("reset_task_agent")) and ha.get("gen_id") == 1

        if reset_meta_first_gen:
            strategy = INITIAL_META_AGENT_INSTRUCTION.format(repo_path=repo_path)
        else:
            strategy = _extract_meta_agent_strategy(
                parent,
                meta_paths,
                fixed_meta_files=fixed_meta_files,
                repo_path=repo_path,
            )
        meta_paths_str = ", ".join(meta_paths)
        rules = (
            METACOGNITIVE_RULES_FIXED_META.format(meta_paths=meta_paths_str)
            if run_baseline == "no_selfimprove"
            else METACOGNITIVE_RULES_SELFIMPROVE.format(meta_paths=meta_paths_str)
        )
        if reset_task_first_gen:
            rules += (
                "\n- Transfer ablation `reset_task_agent` is active for generation 1: "
                "reset task agent logic to a clean domain-neutral baseline before applying improvements."
            )
        code_text = _format_code_and_patches(
            parent,
            ha.get("ancestor_patches"),
            max_chars,
            exclude_paths=meta_paths if run_baseline == "no_selfimprove" else (),
        )
        system_msg = META_AGENT_SYSTEM_TEMPLATE.format(
            system_overview=SYSTEM_OVERVIEW,
            meta_agent_strategy=strategy,
            metacognitive_rules=rules,
            code=code_text,
        )

        archive_mode = (
            "parent_only (no_archive baseline)" if run_baseline == "no_archive" else "full_archive (train_only)"
        )
        archive_text = _format_archive_summary(ha.get("archive_summary"), max_chars // 2)
        evidence_text = _format_train_evidence(rollout, max_chars // 2)
        user_msg = META_AGENT_USER_TEMPLATE.format(
            repo_path=repo_path,
            parent_id=parent.snapshot_id,
            iterations_left=iterations_left,
            archive_mode=archive_mode,
            meta_paths=meta_paths_str,
            archive_summary=archive_text,
            train_evidence=evidence_text,
        )

        attempts = int(ha.get("diagnose_max_attempts", self.max_attempts))
        parsed, reply = self._invoke_json_with_retry(
            ctx, "hyperagents-meta-diagnose", system_msg, user_msg, attempts
        )
        if not parsed:
            summary = str(reply).strip() or "HyperAgents meta agent produced an unstructured proposal."
            return DiagnosisReport(parent_snapshot_id=parent.snapshot_id, summary=summary, plan=summary)

        analysis = str(parsed.get("analysis") or "").strip()
        task_plan = str(parsed.get("task_agent_plan") or "").strip()
        meta_plan = "" if run_baseline == "no_selfimprove" else str(parsed.get("meta_agent_plan") or "").strip()
        impl_plan = str(parsed.get("implementation_plan") or "").strip()

        parts = []
        if task_plan:
            parts.append(f"## Task Agent Plan\n{task_plan}")
        if meta_plan:
            parts.append(f"## Meta Agent Plan\n{meta_plan}")
        if impl_plan:
            parts.append(f"## Implementation Plan\n{impl_plan}")
        plan_text = "\n\n".join(parts).strip() or analysis or json.dumps(parsed, ensure_ascii=False)
        summary = f"{analysis}\n\n{plan_text}".strip() if analysis else plan_text

        findings = ()
        if analysis or task_plan or meta_plan:
            findings = (
                DiagnosticFinding(
                    observation=analysis or task_plan or meta_plan,
                    hypothesis=task_plan or meta_plan or impl_plan,
                    task_ids=tuple(
                        item["task_id"]
                        for item in rollout.get("items", ())
                        if isinstance(item, dict) and "task_id" in item
                    ),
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
