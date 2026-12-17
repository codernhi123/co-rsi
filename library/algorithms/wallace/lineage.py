# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ancestry payload for Wallace RSI draws, including climbed-node diffs and lineage root references."""

from __future__ import annotations

import difflib
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.validation import InvalidOperatorOutput

from .tree import BLANK_ROOT, Node, SearchTree

logger = logging.getLogger(__name__)

NOTES_ARTIFACT = "wallace-notes"
EDITS_ARTIFACT = "wallace-edits"
NOTES_MAX_BYTES = 65536
EDITS_MAX_BYTES = 262144


def lineage_chain(tree: SearchTree, node_id: str) -> list[Node]:
    """Return ancestors from lineage root down to ``node_id`` along ``placed_under``."""
    chain: list[Node] = []
    seen: set[str] = set()
    current = node_id
    while current and current != BLANK_ROOT and current not in seen:
        node = tree.node(current)
        if node is None:
            break
        seen.add(current)
        chain.append(node)
        current = node.placed_under
    chain.reverse()
    return chain


def read_notes(runtime, optimize_key: str) -> dict[str, str]:
    """Read a node's archived hypothesis and explanation, degrading safely if missing or oversized."""
    if not optimize_key or runtime is None:
        return dict(hypothesis="", explanation="")
    try:
        recorded = runtime.artifact(optimize_key, NOTES_ARTIFACT, max_bytes=NOTES_MAX_BYTES)
    except (InvalidOperatorOutput, KeyError, ValueError, OSError) as exc:
        logger.warning("[wallace.lineage] skipping unreadable %s for %s: %s", NOTES_ARTIFACT, optimize_key, exc)
        return dict(hypothesis="", explanation="")
    if not isinstance(recorded, dict):
        return dict(hypothesis="", explanation="")
    return dict(
        hypothesis=str(recorded.get("hypothesis") or "").strip(),
        explanation=str(recorded.get("explanation") or "").strip(),
    )


def read_edits(runtime, optimize_key: str) -> list[dict[str, Any]]:
    """Read a node's archived committed edit list, degrading safely if missing or oversized."""
    if not optimize_key or runtime is None:
        return []
    try:
        recorded = runtime.artifact(optimize_key, EDITS_ARTIFACT, max_bytes=EDITS_MAX_BYTES)
    except (InvalidOperatorOutput, KeyError, ValueError, OSError) as exc:
        logger.warning("[wallace.lineage] skipping unreadable %s for %s: %s", EDITS_ARTIFACT, optimize_key, exc)
        return []
    if not isinstance(recorded, list):
        return []
    return [entry for entry in recorded if isinstance(entry, dict)]


def _normalize_diff_files(
    before_files: Mapping[str, bytes],
    after_files: Mapping[str, bytes],
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Project LiteAgent virtual prompt sections cleanly so compiled files do not duplicate diffs."""
    before = dict(before_files)
    after = dict(after_files)
    prefixes = {
        path[: -len("prompts/sections.json")]
        for path in (*before, *after)
        if path == "prompts/sections.json" or path.endswith("/prompts/sections.json")
    }
    for prefix in prefixes:
        sec_json = f"{prefix}prompts/sections.json"
        sys_md = f"{prefix}prompts/system.md"
        sec_sys = f"{prefix}prompts/sections/system.md"
        if sec_json not in before and sec_sys not in before and sys_md in before:
            before[sec_sys] = before[sys_md]
        if sec_json not in after and sec_sys not in after and sys_md in after:
            after[sec_sys] = after[sys_md]
        before.pop(sec_json, None)
        after.pop(sec_json, None)
        before.pop(sys_md, None)
        after.pop(sys_md, None)
    return before, after


def unified_snapshot_diff(
    before_files: Mapping[str, bytes],
    after_files: Mapping[str, bytes],
    *,
    before_id: str,
    after_id: str,
) -> str:
    """Compute a unified diff over UTF-8 files between two visible snapshot views."""
    norm_before, norm_after = _normalize_diff_files(before_files, after_files)
    chunks: list[str] = []
    for path in sorted(set(norm_before) | set(norm_after)):
        old_raw = norm_before.get(path)
        new_raw = norm_after.get(path)
        if old_raw == new_raw:
            continue
        old_lines = _decode_lines(old_raw) if old_raw is not None else []
        new_lines = _decode_lines(new_raw) if new_raw is not None else []
        fromfile = f"{before_id}/{path}" if old_raw is not None else "/dev/null"
        tofile = f"{after_id}/{path}" if new_raw is not None else "/dev/null"
        diff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile))
        if diff:
            chunks.append(diff)
    return "".join(chunks)


def _decode_lines(raw: bytes) -> list[str]:
    return raw.decode("utf-8", errors="replace").splitlines(keepends=True)


def compute_node_diff(runtime, tree: SearchTree, node: Node, optimize_key: str) -> str:
    """Compute diff against ``placed_under`` (or ``derived_from`` for lineage roots), regenerating on climbs."""
    if runtime is None:
        return ""
    base_id = node.derived_from if node.placed_under == BLANK_ROOT else node.placed_under
    base_node = tree.node(base_id)
    if base_node is not None and hasattr(runtime, "view"):
        try:
            before = runtime.view(base_node.snapshot_id).files
            after = runtime.view(node.snapshot_id).files
            return unified_snapshot_diff(before, after, before_id=base_node.node_id, after_id=node.node_id)
        except (KeyError, ValueError, OSError):
            pass
    if not optimize_key:
        return ""
    try:
        result = runtime.result(optimize_key)
    except (KeyError, TypeError):
        return ""
    return str(result.get("diff") or "") if isinstance(result, dict) else ""


def lineage_payload(
    tree: SearchTree,
    node_id: str,
    task_ids: Sequence[str],
    *,
    attempts: Mapping[str, Mapping[str, Any]] | None = None,
    runtime=None,
) -> list[dict[str, Any]]:
    """Return ancestry payload (lineage root first) with results, notes, diffs, and snapshot IDs."""
    chain = lineage_chain(tree, node_id)
    if len(chain) < 2:
        return []
    attempt_map = attempts or {}
    payload: list[dict[str, Any]] = []
    for position, node in enumerate(chain):
        attempt = attempt_map.get(node.node_id) or {}
        optimize_key = str(attempt.get("optimize_key") or "")
        notes = read_notes(runtime, optimize_key)
        diff = "" if position == 0 else compute_node_diff(runtime, tree, node, optimize_key)
        payload.append(
            dict(
                node_id=node.node_id,
                snapshot_id=node.snapshot_id,
                derived_from=node.derived_from,
                placed_under=node.placed_under,
                dead=node.dead,
                is_root=position == 0,
                results=_results(node, task_ids),
                diff=diff,
                hypothesis=notes.get("hypothesis", ""),
                explanation=notes.get("explanation", ""),
            )
        )
    return payload


def _results(node: Node, task_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for task in task_ids:
        ev = node.evidence.get(task)
        if ev is None:
            results[task] = dict(passes=0, episodes=0, counted_by="")
            continue
        results[task] = dict(
            passes=ev.effective.tally.passes,
            episodes=ev.effective.tally.measured,
            counted_by=ev.count_source,
        )
    return results
