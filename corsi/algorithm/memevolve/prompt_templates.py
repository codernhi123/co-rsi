# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prompt builders and output parsers for MemEvolve (Analyze, Generate, Repair)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.orchestration.operator.shared.evidence import format_trace_events, truncate_head_tail

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_PY_FENCE_RE = re.compile(r"```python\s*([\s\S]*?)```", re.IGNORECASE)


def format_train_evidence(
    train_items: Sequence[Mapping[str, Any]],
    *,
    max_trace_chars: int = 3000,
    max_evidence_chars: int = 24000,
) -> str:
    """Render public Train feedback separating failed and successful examples."""
    failed: list[str] = []
    succeeded: list[str] = []
    for idx, item in enumerate(train_items, 1):
        task_id = str(item.get("task_id") or f"task-{idx}")
        score = item.get("score")
        question = str(item.get("input") or "")
        outputs = item.get("outputs") or ()
        first_out = outputs[0] if outputs and isinstance(outputs[0], Mapping) else {}
        answer = str(first_out.get("answer") or "")
        error = str(first_out.get("error") or "")
        trace = first_out.get("trace")
        lines = [f"### Task {task_id} (score={score})"]
        if question:
            lines.append("Question: " + truncate_head_tail(question, 1000, label="question truncated"))
        if answer:
            lines.append("Model Answer: " + truncate_head_tail(answer, 1000, label="answer truncated"))
        if error:
            lines.append("Error: " + truncate_head_tail(error, 600, label="error truncated"))
        if trace not in (None, "", [], {}):
            lines.append("Trace:\n" + format_trace_events(trace, max_trace_chars))
        block = "\n".join(lines)
        is_success = isinstance(score, (int, float)) and float(score) >= 0.99
        if is_success:
            succeeded.append(block)
        else:
            failed.append(block)

    sections: list[str] = [
        f"Overview: {len(train_items)} Train tasks ({len(succeeded)} high-scoring, {len(failed)} failed/partial)."
    ]
    if failed:
        sections.append("## Failed / Partial Tasks\n" + "\n\n".join(failed[:4]))
    if succeeded:
        sections.append("## Successful Tasks\n" + "\n\n".join(succeeded[:3]))
    return truncate_head_tail("\n\n".join(sections), max_evidence_chars, label="evidence truncated")


def build_analysis_messages(
    *,
    mode: str,
    current_implementation: str,
    memory_preview: str,
    train_evidence: str,
    slot: int,
    existing_systems: Sequence[str],
) -> list[dict[str, str]]:
    """Build Phase 1 (Analyze) messages mirroring MemEvolve's 3-part analysis directive."""
    system = (
        "You are a Self-Evolving Memory System Analysis Agent for MemEvolve.\n"
        "Analyze the current memory system across three core operations: "
        "PROVIDE (retrieval at BEGIN/IN phases), TAKE-IN (experience encoding/distillation), "
        "and MANAGEMENT (storage schema, indexing, weighting, pruning, deduplication).\n\n"
        "System Boundaries:\n"
        "- The core agent action loop and underlying LLM cannot be modified.\n"
        "- Only the memory system implementation and memory store may evolve.\n"
        "- Propose concrete, agentic, pattern-based architectural improvements (not case-specific hacks).\n\n"
        "Required Output Structure:\n"
        "### PART 1: IMPLEMENTATION ANALYSIS (PROVIDE / TAKE-IN / MANAGEMENT)\n"
        "### PART 2: STRENGTHS AND WEAKNESSES (grounded in failed vs successful tasks)\n"
        "### PART 3: IMPROVEMENT RECOMMENDATIONS (prioritized with Low/Medium/High complexity)\n"
        "End with READY_TO_GENERATE."
    )
    existing_note = ", ".join(existing_systems) if existing_systems else "(none yet)"
    user = (
        f"Evolution Mode: {mode}\n"
        f"Candidate Perspective Slot: {slot}\n"
        f"Previously Explored System Names (do not repeat): {existing_note}\n\n"
        f"## Current Memory Implementation\n```python\n{current_implementation}\n```\n\n"
        f"## Current Memory Store Preview\n```json\n{memory_preview}\n```\n\n"
        f"## Public Train Task Evidence\n{train_evidence}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def build_provider_generation_messages(
    *,
    analysis_report: str,
    current_code: str,
    memory_preview: str,
    train_evidence: str,
    creativity_index: float,
    slot: int,
    existing_systems: Sequence[str],
    store_path: str,
    max_memory_entries: int,
    clear_storage: bool,
) -> list[dict[str, str]]:
    """Build Phase 2 (Generate) messages to evolve a LiteAgent Python Memory Rail + memory store."""
    creativity_band = (
        "conservative" if creativity_index < 0.3 else ("moderate" if creativity_index < 0.7 else "highly creative")
    )
    existing_note = ", ".join(existing_systems) if existing_systems else "(none)"
    storage_directive = (
        "Start from a fresh distilled memory store for this candidate (do not copy stale noise)."
        if clear_storage
        else "Preserve high-utility prior memory entries while consolidating new lessons from Train evidence."
    )
    system = (
        "You are the MemEvolve Phase 2 Memory System Generator.\n"
        "Design an improved, self-contained Python LiteAgent Memory Rail and distilled memory store "
        "covering all four EvolveLab design axes: Encoding, Storage, Retrieval (BEGIN & IN), and Management.\n\n"
        "Hard Technical Contract:\n"
        "1. `provider_code` MUST be valid standalone Python defining top-level `class Rail(AgentRail)` "
        "imported via `try: from runtime.rail_base import AgentRail except ImportError: "
        "from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail`.\n"
        "2. `Rail.__init__(self)` MUST accept zero required arguments (`Rail()`).\n"
        "3. `Rail` MUST implement `init(self, agent)` (BEGIN phase: read "
        f"`Path(agent.config['context'].workspace.root) / '{store_path}'`, retrieve relevant memories for "
        "`agent.config['context'].question`, append concise guidance to "
        "`agent.config['context'].workspace.system_prompt`) and SHOULD implement "
        "`async def before_model_call(self, ctx)` (IN phase: contextual retrieval using "
        "`ctx.config['context'].tool_history` / turn state; merge updates into the leading "
        "`messages[0]` system message rather than appending mid-conversation system messages; "
        "optional LLM routing via `await agent_ctx.model_call(...)`).\n"
        "4. Use only Python stdlib safe modules (json, math, re, collections, dataclasses, pathlib, typing, heapq, "
        "difflib, itertools, functools, statistics) + AgentRail. NEVER import os, sys, subprocess, socket, http, "
        "requests, httpx, urllib, shutil, ctypes, importlib, or call eval/exec/__import__.\n"
        "5. `memory_store` MUST be a JSON object `{\"schema_version\": 1, \"entries\": [...], \"metadata\": {...}}` "
        f"with at most {max_memory_entries} reusable, generalizable entries (never memorize benchmark answers).\n"
        f"6. {storage_directive}\n\n"
        "Return ONLY a single JSON object with keys:\n"
        '{"system_name": "unique_snake_case_name", "design_summary": "...", '
        '"provider_code": "...full python module...", "memory_store": {...}}'
    )
    user = (
        f"Candidate Slot: {slot}\n"
        f"Creativity Index: {creativity_index:.2f} ({creativity_band})\n"
        f"Existing System Names (MUST NOT reuse): {existing_note}\n\n"
        f"## Phase 1 Analysis Insights\n{analysis_report or '(none)'}\n\n"
        f"## Reference / Current Memory Rail Code\n```python\n{current_code}\n```\n\n"
        f"## Prior Memory Store Preview\n```json\n{memory_preview}\n```\n\n"
        f"## Public Train Evidence\n{train_evidence}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def build_repair_messages(
    *,
    failed_code: str,
    issues: Sequence[str],
    store_path: str,
) -> list[dict[str, str]]:
    """Build bounded Phase 3 repair messages for static validation failures."""
    bullet_issues = "\n".join(f"- {issue}" for issue in issues)
    system = (
        "You are fixing static validation issues in a MemEvolve LiteAgent Memory Rail (`rails/memory.py`).\n"
        "Preserve the intended memory architecture while resolving every listed error.\n"
        f"Ensure `class Rail(AgentRail)` has zero-arg `__init__`, reads `{store_path}` safely, "
        "and uses only allowed safe stdlib imports.\n"
        "Return ONLY a JSON object: {\"provider_code\": \"...fixed python module...\"}."
    )
    user = f"## Validation Issues\n{bullet_issues}\n\n## Previous Code\n```python\n{failed_code}\n```"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_json_object(raw: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw LLM output or fenced markdown."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    candidates = [text]
    for match in _JSON_FENCE_RE.finditer(text):
        candidates.append(match.group(1).strip())
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        end_brace = last_brace + 1
        candidates.append(text[first_brace:end_brace])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_provider_generation(raw: str) -> dict[str, Any] | None:
    """Parse Phase 2 generator output from JSON or upstream-style Markdown blocks."""
    parsed = parse_json_object(raw)
    if parsed is not None and isinstance(parsed.get("provider_code"), str):
        return {
            "system_name": str(parsed.get("system_name") or "").strip(),
            "design_summary": str(parsed.get("design_summary") or "").strip(),
            "provider_code": parsed["provider_code"],
            "memory_store": parsed.get("memory_store"),
        }
    py_match = _PY_FENCE_RE.search(raw or "")
    if not py_match:
        return None
    name_match = re.search(r"\*\*(?:Enum Value|System Name|Module Name)\*\*:\s*([A-Za-z0-9_-]+)", raw)
    store_obj = None
    for match in _JSON_FENCE_RE.finditer(raw):
        try:
            candidate = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(candidate, (dict, list)):
            store_obj = candidate
            break
    return {
        "system_name": name_match.group(1) if name_match else "",
        "design_summary": "",
        "provider_code": py_match.group(1).strip() + "\n",
        "memory_store": store_obj,
    }


def parse_repair_code(raw: str) -> str | None:
    """Parse repaired Python code from JSON or fenced Python block."""
    parsed = parse_json_object(raw)
    if parsed is not None and isinstance(parsed.get("provider_code"), str) and parsed["provider_code"].strip():
        return parsed["provider_code"]
    py_match = _PY_FENCE_RE.search(raw or "")
    if py_match and py_match.group(1).strip():
        return py_match.group(1).strip() + "\n"
    return None
