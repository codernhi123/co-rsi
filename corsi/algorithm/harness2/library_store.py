# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-domain improvement library R_t, stream ordering, blind anonymization, and label-free rollout views."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.harness2.surface import component_inventory, decode_text_files
from corsi.orchestration.operator.shared.evidence import (
    extract_train_item_evidence,
    format_trace_events,
    sanitize_train_report,
    truncate_head_tail,
)


def create_initial_state(
    *,
    root_snapshot_id: str,
    baseline_val_score: float | None = None,
    baseline_val_eval_id: str | None = None,
    mode: str = "offline",
) -> dict[str, Any]:
    """Initialize checkpointable Harness^2 state."""
    return {
        "mode": mode,
        "root_snapshot_id": root_snapshot_id,
        "best_snapshot_id": root_snapshot_id,
        "best_val_score": baseline_val_score,
        "best_val_eval_id": baseline_val_eval_id,
        "last_adopted_snapshot_id": root_snapshot_id,
        "consolidated_snapshot_id": None,
        "completed_tasks": 0,
        "libraries": {},
        "task_records": [],
        "validated_snapshots": (
            {root_snapshot_id: {"eval_id": baseline_val_eval_id, "score": baseline_val_score}}
            if baseline_val_eval_id
            else {}
        ),
        "eval_ids": [baseline_val_eval_id] if baseline_val_eval_id else [],
        "online_base_scores": [],
        "online_adopted_scores": [],
    }


def resolve_task_domain(task: Any, domain_field: str | None) -> str:
    """Resolve a task's domain bucket from public_input metadata, defaulting to 'default'."""
    public_input = getattr(task, "public_input", None)
    if isinstance(public_input, Mapping):
        candidates = (domain_field,) if domain_field else ("domain", "category", "topic", "practice_area")
        for key in candidates:
            if not key:
                continue
            val = public_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "default"


def build_task_stream(
    tasks: Sequence[Any],
    *,
    domain_field: str | None,
    seed: int,
    shuffle: bool,
    max_tasks_per_domain: int | None = None,
) -> list[tuple[str, str]]:
    """Build deterministic ``(domain, task_id)`` stream aligned with Harness^2 ``stream_order``."""
    by_domain: dict[str, list[str]] = {}
    for task in tasks:
        if getattr(task, "split", None) != "train":
            continue
        domain = resolve_task_domain(task, domain_field)
        by_domain.setdefault(domain, []).append(str(task.task_id))

    domains = sorted(by_domain)
    if shuffle:
        ordered_domains = list(domains)
        random.Random(f"{seed}:__domains__").shuffle(ordered_domains)
    else:
        ordered_domains = sorted(domains, key=lambda d: (-len(by_domain.get(d, ())), d))

    stream: list[tuple[str, str]] = []
    for domain in ordered_domains:
        task_ids = sorted(by_domain.get(domain, ()))
        if shuffle:
            random.Random(f"{seed}:{domain}").shuffle(task_ids)
        if max_tasks_per_domain is not None:
            task_ids = task_ids[: max(0, int(max_tasks_per_domain))]
        stream.extend((domain, task_id) for task_id in task_ids)
    return stream


def _excel_label(index: int) -> str:
    """Map 0, 1, ... to A..Z, AA..AZ, ... for deterministic anonymous candidate IDs."""
    out = ""
    num = int(index) + 1
    while num:
        num, rem = divmod(num - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def assign_anonymous_ids(
    labels: Sequence[str],
    *,
    task_id: str,
    k: int,
    recursion_mode: str,
) -> dict[str, str]:
    """Deterministic shuffled mapping ``anon_id -> candidate_label`` matching Harness^2 selection."""
    token = "agg" if recursion_mode == "parallel" else "seq"
    digest = hashlib.sha1(f"{task_id}|{k}|{token}".encode()).hexdigest()[:12]
    ordered = sorted(labels)
    random.Random(int(digest, 16)).shuffle(ordered)
    return {_excel_label(idx): label for idx, label in enumerate(ordered)}


def has_valid_experience(experience: Mapping[str, Any] | None) -> bool:
    """Return True only when reflection yielded concrete cue, lesson, and evidence."""
    if not isinstance(experience, Mapping):
        return False
    return all(
        isinstance(experience.get(key), str) and bool(str(experience.get(key) or "").strip())
        for key in ("cue", "lesson", "evidence")
    )


def add_library_entry(
    state: dict[str, Any],
    domain: str,
    *,
    task_id: str,
    snapshot_id: str,
    label: str,
    why: str,
    experience: Mapping[str, Any] | None,
    inventory: str,
) -> bool:
    """Persist an adopted harness and its EXPERIENCE record into the domain library if supported."""
    if not has_valid_experience(experience):
        return False
    exp = dict(experience or {})
    entry = {
        "task_id": task_id,
        "snapshot_id": snapshot_id,
        "adopted_label": label,
        "components": inventory,
        "why": why.strip(),
        "edits": str(exp.get("edits") or "").strip(),
        "cue": str(exp.get("cue") or "").strip(),
        "lesson": str(exp.get("lesson") or "").strip(),
        "evidence": str(exp.get("evidence") or "").strip(),
        "confidence": str(exp.get("confidence") or "").strip(),
    }
    libraries = state.setdefault("libraries", {})
    domain_entries = list(libraries.get(domain) or ())
    domain_entries = [item for item in domain_entries if item.get("task_id") != task_id]
    domain_entries.append(entry)
    libraries[domain] = domain_entries
    return True


def format_experience_md(entry: Mapping[str, Any]) -> str:
    """Render one library entry's EXPERIENCE.md representation."""
    lines = [
        f"# {entry.get('task_id', 'task')}",
        "",
        f"- adopted: `{entry.get('adopted_label', '')}` (snapshot `{entry.get('snapshot_id', '')}`)",
        f"- components: {entry.get('components', '')}",
        "",
    ]
    why = str(entry.get("why") or "").strip()
    if why:
        lines.extend(["## Why this was chosen", why, ""])
    edits = str(entry.get("edits") or "").strip()
    if edits:
        lines.extend(["## What each edit did", edits, ""])
    lines.append("## Transferable lesson")
    for field in ("cue", "lesson", "evidence", "confidence"):
        val = str(entry.get(field) or "").strip()
        if val:
            lines.append(f"- **{field}**: {val}")
    return "\n".join(lines).strip()


def render_library_index(entries: Sequence[Mapping[str, Any]], domain: str) -> str:
    """Render INDEX.md for one domain library."""
    rows = [
        f"# Library — {domain}",
        "",
        "Each entry records an earlier task in this domain whose harness was adopted, "
        "its component inventory, and the transferable lesson supported by execution contrasts.",
        "",
    ]
    if not entries:
        rows.append("_(empty — this is the first task in this domain)_")
        return "\n".join(rows)
    for entry in entries:
        tid = str(entry.get("task_id") or "")
        rows.append(f"## Entry `{tid}`")
        rows.append(f"- snapshot: `{entry.get('snapshot_id', '')}` — {entry.get('components', '')}")
        if entry.get("cue"):
            rows.append(f"- cue: {entry.get('cue')}")
        if entry.get("lesson"):
            rows.append(f"- lesson: {entry.get('lesson')}")
        rows.append("")
    return "\n".join(rows).strip()


def render_library_context(
    entries: Sequence[Mapping[str, Any]],
    *,
    domain: str,
    snapshot_reader: Any,
    base_files: Mapping[str, str] | None = None,
    editable_paths: Sequence[str] = (),
    path_filter: Any = None,
    max_entries: int = 5,
    max_chars: int = 8000,
) -> str:
    """Build bounded library context (INDEX.md + EXPERIENCE.md + changed component files)."""
    if not entries:
        return "(empty — no earlier entries in this domain library yet)"

    raw_index = render_library_index(entries, domain)
    index_budget = max(400, max_chars // 3)
    bounded_index = (
        truncate_head_tail(raw_index, index_budget, label="library index truncated")
        if len(raw_index) > index_budget
        else raw_index
    )
    parts: list[str] = [bounded_index]
    keep_count = max(1, int(max_entries))
    recent = list(entries)[-keep_count:]
    editable_set = set(editable_paths)
    used = len(parts[0])

    for entry in recent:
        block_lines = ["---", format_experience_md(entry)]
        snap_id = str(entry.get("snapshot_id") or "")
        if snap_id and callable(snapshot_reader):
            raw_files = snapshot_reader(snap_id)
            if isinstance(raw_files, Mapping):
                text_files = decode_text_files(raw_files)
                selected_paths: list[str] = []
                for rel in sorted(text_files):
                    if callable(path_filter):
                        if not path_filter(rel):
                            continue
                    elif editable_set and rel not in editable_set:
                        continue
                    if base_files is not None and text_files.get(rel) == base_files.get(rel):
                        continue
                    selected_paths.append(rel)
                removed_paths: list[str] = []
                if base_files is not None:
                    for rel in sorted(base_files):
                        if rel in text_files:
                            continue
                        if callable(path_filter):
                            if not path_filter(rel):
                                continue
                        elif editable_set and rel not in editable_set:
                            continue
                        removed_paths.append(rel)
                if selected_paths or removed_paths:
                    heading = (
                        "### Adopted Harness Changed Files"
                        if base_files is not None
                        else "### Adopted Harness Editable Files"
                    )
                    block_lines.append(heading)
                    for rel in selected_paths:
                        body = text_files.get(rel, "")
                        preview = truncate_head_tail(body, 1200, label="library file truncated")
                        block_lines.append(f"#### `{rel}`\n```\n{preview}\n```")
                    if removed_paths:
                        block_lines.append("Deleted files: " + ", ".join(f"`{rel}`" for rel in removed_paths))
        block = "\n\n".join(block_lines)
        remaining = max_chars - used
        if remaining <= 120:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[library context truncated]"
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


def extract_label_free_rollout(
    report: Mapping[str, Any],
    *,
    label: str,
    task_id: str,
    task_public_input: Any = None,
    max_trace_chars: int = 4000,
    max_deliverable_chars: int = 4000,
) -> dict[str, Any]:
    """Project a Train EvaluationReport into strictly answer-free behavioral evidence.

    Enforces both CO-RSI S-05 sanitization (via ``sanitize_train_report``) and Harness^2's
    answer-free discipline: scores, grading statuses, and grader feedback are completely removed.
    """
    safe_report = sanitize_train_report(report)
    items = safe_report.get("items") or ()
    matched: Mapping[str, Any] | None = None
    for item in items:
        if isinstance(item, Mapping) and str(item.get("task_id") or "") == task_id:
            matched = item
            break
    if matched is None and items and isinstance(items[0], Mapping):
        matched = items[0]

    task_prompt = ""
    deliverable = ""
    trace_text = ""
    exec_error = ""
    if matched is not None:
        ev = extract_train_item_evidence(matched)
        task_prompt = str(ev.get("task_prompt") or "")
        deliverable = str(ev.get("answer") or "")
        raw_trace = ev.get("trace")
        if raw_trace is not None:
            trace_text = format_trace_events(raw_trace, max_trace_chars)
        err = str(ev.get("error") or "")
        if err and "Grading failed" not in err:
            exec_error = err

    if not task_prompt and task_public_input is not None:
        if isinstance(task_public_input, str):
            task_prompt = task_public_input
        elif isinstance(task_public_input, Mapping):
            for key in ("question", "prompt", "task", "instruction", "query", "input"):
                val = task_public_input.get(key)
                if isinstance(val, str) and val.strip():
                    task_prompt = val
                    break
            if not task_prompt:
                task_prompt = json.dumps(dict(task_public_input), ensure_ascii=False, sort_keys=True)
        else:
            task_prompt = str(task_public_input)

    if len(deliverable) > max_deliverable_chars:
        deliverable = deliverable[:max_deliverable_chars] + "\n...[deliverable truncated]"

    delivered = bool(deliverable.strip())
    return {
        "label": label,
        "task_id": task_id,
        "task_prompt": truncate_head_tail(task_prompt, 3000, label="task prompt truncated"),
        "deliverable": deliverable,
        "trace": trace_text or "(no trajectory events recorded)",
        "error": exec_error[:400],
        "delivered": delivered,
        "ok": delivered or (trace_text != "" and not exec_error),
    }


def extract_rollout_telemetry_score(report: Mapping[str, Any] | None, metric: str) -> float | None:
    """Read scalar primary metric for post-hoc telemetry ONLY (never exposed to models)."""
    if not isinstance(report, Mapping):
        return None
    metrics = report.get("metrics")
    if isinstance(metrics, Mapping):
        val = metrics.get(metric)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def all_state_snapshots(state: Mapping[str, Any]) -> list[str]:
    """Collect deduplicated snapshot IDs referenced by Harness^2 state for round checkpoints."""
    snaps: list[str] = []
    for key in (
        "root_snapshot_id",
        "best_snapshot_id",
        "last_adopted_snapshot_id",
        "consolidated_snapshot_id",
    ):
        val = state.get(key)
        if isinstance(val, str) and val:
            snaps.append(val)
    libraries = state.get("libraries") or {}
    if isinstance(libraries, Mapping):
        for domain in sorted(libraries):
            for entry in libraries.get(domain) or ():
                if isinstance(entry, Mapping):
                    snap = entry.get("snapshot_id")
                    if isinstance(snap, str) and snap:
                        snaps.append(snap)
    validated = state.get("validated_snapshots") or {}
    if isinstance(validated, Mapping):
        for snap in sorted(validated):
            if isinstance(snap, str) and snap:
                snaps.append(snap)
    return list(dict.fromkeys(snaps))


def record_eval_id(state: dict[str, Any], eval_id: str | None) -> None:
    if not eval_id:
        return
    eval_ids = state.setdefault("eval_ids", [])
    if eval_id not in eval_ids:
        eval_ids.append(eval_id)


def library_inventory_summary(state: Mapping[str, Any]) -> dict[str, int]:
    libraries = state.get("libraries") or {}
    if not isinstance(libraries, Mapping):
        return {}
    return {str(domain): len(entries or ()) for domain, entries in sorted(libraries.items())}


def snapshot_inventory_from_bytes(raw_files: Mapping[str, bytes | str]) -> str:
    return component_inventory(decode_text_files(raw_files))
