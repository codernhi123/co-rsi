# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Context-line matching and multi-tier fallback unified diff engine for SkillAdam.

Clean-room implementation faithful to upstream ``skilladam/core/diff_apply.py``:
  - Ignores inaccurate LLM ``@@`` line numbers by locating hunks via context+delete lines.
  - Tier 1: exact match -> stripped-whitespace match -> markdown list ``- `` dash recovery.
  - Tier 3: intent-based fallback for pure-add and pure-delete hunks when context drifts.
  - Detailed per-hunk diagnostics (``diagnose_patch_failure``) for patch retry feedback.
  - Enforces single-skill path safety and Adam hunk edit budget.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

_HUNK_HEADER_RE = re.compile(
    r"^@@\s+-(?P<old_start>\d+)(?:,(?P<old_count>\d+))?\s+"
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))?\s+@@.*$"
)


class PatchApplyError(ValueError):
    """Raised when a unified diff patch cannot be applied cleanly."""


@dataclass(frozen=True)
class PatchHunk:
    """One parsed unified diff hunk."""

    target_path: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    operations: tuple[tuple[str, str], ...]
    order: int

    @property
    def context_and_deletes(self) -> list[str]:
        return [content for op, content in self.operations if op in (" ", "-")]


@dataclass
class ApplyReport:
    """Structured result of multi-tier unified diff application."""

    text: str
    hunks_total: int = 0
    hunks_strict: int = 0
    hunks_intent: int = 0
    hunks_failed: int = 0
    fail_diagnostics: list[str] = field(default_factory=list)

    @property
    def all_failed(self) -> bool:
        return self.hunks_total > 0 and self.hunks_failed == self.hunks_total

    @property
    def mode(self) -> str:
        if self.hunks_total == 0:
            return "empty"
        if self.hunks_failed == self.hunks_total:
            return "failed"
        if self.hunks_intent > 0 or self.hunks_failed > 0:
            return "fallback"
        return "strict"

    def summary(self) -> str:
        return (
            f"hunks={self.hunks_total} (strict={self.hunks_strict}, "
            f"intent={self.hunks_intent}, failed={self.hunks_failed})"
        )


def _normalize_header_path(raw_value: str) -> str:
    cleaned = raw_value.split("\t", 1)[0].strip()
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    return cleaned


def _looks_like_file_header(lines: list[str], index: int) -> bool:
    line = lines[index]
    if line.startswith("--- "):
        if index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
            return True
        path = line[4:].split("\t", 1)[0].strip()
        return path == "/dev/null" or path.startswith(("a/", "b/"))
    if line.startswith("+++ "):
        path = line[4:].split("\t", 1)[0].strip()
        return path == "/dev/null" or path.startswith(("a/", "b/"))
    return False


def _blank_ends_hunk(lines: list[str], index: int) -> bool:
    cursor = index + 1
    while cursor < len(lines) and lines[cursor] == "":
        cursor += 1
    if cursor >= len(lines):
        return True
    return bool(_HUNK_HEADER_RE.match(lines[cursor]) or _looks_like_file_header(lines, cursor))


def _strip_diff_fence(patch: str) -> str:
    stripped = patch.strip()
    if stripped.startswith("```"):
        first_nl = stripped.find("\n")
        if first_nl != -1 and stripped.endswith("```"):
            body_start = first_nl + 1
            return stripped[body_start:-3].strip()
    return stripped


def _header_matches_target(header_path: str, selected_path: str) -> bool:
    if not header_path or header_path == "/dev/null":
        return True
    if header_path == selected_path:
        return True
    # Upstream SkillAdam prompts use canonical ``--- a/SKILL.md`` / ``+++ b/SKILL.md``.
    return header_path == PurePosixPath(selected_path).name


def parse_patch_hunks(patch: str, *, selected_path: str) -> tuple[PatchHunk, ...]:
    """Parse a unified diff targeting ``selected_path`` (or canonical ``SKILL.md``)."""
    lines = _strip_diff_fence(patch).replace("\r\n", "\n").split("\n")
    hunks: list[PatchHunk] = []
    idx = 0
    current_target = selected_path
    saw_file_header = False

    while idx < len(lines):
        if lines[idx].startswith("--- ") and idx + 1 < len(lines) and lines[idx + 1].startswith("+++ "):
            saw_file_header = True
            old_p = _normalize_header_path(lines[idx][4:])
            new_p = _normalize_header_path(lines[idx + 1][4:])
            chosen = new_p if new_p != "/dev/null" else old_p
            if not _header_matches_target(old_p, selected_path) or not _header_matches_target(new_p, selected_path):
                raise PatchApplyError(f"Expected unified diff for the selected skill {selected_path!r}, got {chosen!r}")
            current_target = selected_path
            idx += 2
            continue

        match = _HUNK_HEADER_RE.match(lines[idx])
        if match is None:
            idx += 1
            continue

        old_start = int(match.group("old_start"))
        old_count = int(match.group("old_count") or 1)
        new_start = int(match.group("new_start"))
        new_count = int(match.group("new_count") or 1)
        idx += 1

        operations: list[tuple[str, str]] = []
        while idx < len(lines):
            line = lines[idx]
            if _HUNK_HEADER_RE.match(line) or _looks_like_file_header(lines, idx):
                break
            if line == "" and _blank_ends_hunk(lines, idx):
                break
            if line == r"\ No newline at end of file":
                idx += 1
                continue
            if line.startswith("+"):
                operations.append(("+", line[1:]))
            elif line.startswith("-"):
                operations.append(("-", line[1:]))
            elif line.startswith(" "):
                operations.append((" ", line[1:]))
            elif line == "":
                operations.append((" ", ""))
            else:
                operations.append((" ", line))
            idx += 1

        if operations:
            hunks.append(
                PatchHunk(
                    target_path=current_target,
                    old_start=old_start,
                    old_count=old_count,
                    new_start=new_start,
                    new_count=new_count,
                    operations=tuple(operations),
                    order=len(hunks),
                )
            )

    if not hunks:
        if saw_file_header:
            raise PatchApplyError("No patch hunks found after diff header")
        raise PatchApplyError("No valid unified diff hunks found")
    return tuple(hunks)


def _match_recover_dash(lines: list[str], start: int, pattern: list[str]) -> bool:
    for offset, expected in enumerate(pattern):
        orig = lines[start + offset]
        if orig == expected or orig.strip() == expected.strip():
            continue
        if orig.startswith("- ") and not expected.startswith("- "):
            if orig in ("- " + expected, "-" + expected):
                continue
        return False
    return True


def _find_hunk_position(lines: list[str], hunk: PatchHunk) -> int:
    pattern = hunk.context_and_deletes
    if not pattern:
        return len(lines)
    pat_len = len(pattern)
    limit = len(lines) - pat_len + 1

    # Tier 1a: exact line match
    for start in range(limit):
        end = start + pat_len
        if lines[start:end] == pattern:
            return start

    # Tier 1b: stripped whitespace match
    stripped = [item.strip() for item in pattern]
    for start in range(limit):
        if [lines[start + j].strip() for j in range(pat_len)] == stripped:
            return start

    # Tier 1c: markdown list dash ambiguity recovery
    for start in range(limit):
        if _match_recover_dash(lines, start, pattern):
            return start

    raise PatchApplyError(f"Cannot locate hunk in original text; first context line: {pattern[0]!r}")


def _apply_hunk_at(lines: list[str], hunk: PatchHunk, pos: int) -> list[str]:
    result = lines[:pos]
    cursor = pos
    for op, content in hunk.operations:
        if op == " ":
            result.append(lines[cursor] if cursor < len(lines) else content)
            if cursor < len(lines):
                cursor += 1
        elif op == "-":
            cursor += 1
        elif op == "+":
            result.append(content)
    result.extend(lines[cursor:])
    return result


def _try_intent_apply(lines: list[str], hunk: PatchHunk) -> list[str] | None:
    """Tier 3 intent-based fallback for pure-add or pure-delete hunks."""
    has_add = any(op == "+" for op, _ in hunk.operations)
    has_del = any(op == "-" for op, _ in hunk.operations)
    if has_add == has_del:
        return None

    if has_add:
        updated = list(lines)
        ops = hunk.operations
        idx = 0
        while idx < len(ops):
            if ops[idx][0] != "+":
                idx += 1
                continue
            anchor: int | None = None
            for back in range(idx - 1, -1, -1):
                if ops[back][0] != " ":
                    continue
                cand = ops[back][1]
                if not cand.strip():
                    continue
                for pos in range(len(updated) - 1, -1, -1):
                    if updated[pos] == cand or updated[pos].strip() == cand.strip():
                        anchor = pos
                        break
                if anchor is not None:
                    break
            add_block: list[str] = []
            while idx < len(ops) and ops[idx][0] == "+":
                add_block.append(ops[idx][1])
                idx += 1
            if anchor is None:
                after_anchor: int | None = None
                for fwd in range(idx, len(ops)):
                    if ops[fwd][0] != " ":
                        continue
                    cand = ops[fwd][1]
                    if not cand.strip():
                        continue
                    for pos, existing in enumerate(updated):
                        if existing == cand or existing.strip() == cand.strip():
                            after_anchor = pos
                            break
                    if after_anchor is not None:
                        break
                if after_anchor is not None:
                    updated = updated[:after_anchor] + add_block + updated[after_anchor:]
                else:
                    updated.extend(add_block)
            else:
                split_at = anchor + 1
                updated = updated[:split_at] + add_block + updated[split_at:]
        return updated

    updated = list(lines)
    for op, content in hunk.operations:
        if op != "-":
            continue
        matched_idx: int | None = None
        for pos, existing in enumerate(updated):
            is_dash = existing.startswith("- ") and (
                existing in ("- " + content, "-" + content) or existing[2:].strip() == content.strip()
            )
            if existing == content or existing.strip() == content.strip() or is_dash:
                matched_idx = pos
                break
        if matched_idx is None:
            return None
        updated.pop(matched_idx)
    return updated


def _best_partial_match(lines: list[str], pattern: list[str]) -> tuple[int, int]:
    pat_len = len(pattern)
    best_pos, best_score = -1, 0
    for start in range(max(1, len(lines) - pat_len + 1)):
        check_len = min(pat_len, len(lines) - start)
        score = 0
        for offset in range(check_len):
            orig_line = lines[start + offset]
            pat_line = pattern[offset]
            if orig_line == pat_line or orig_line.strip() == pat_line.strip():
                score += 1
        if score > best_score:
            best_pos, best_score = start, score
    return best_pos, best_score


def diagnose_patch_failure(original: str, patch: str, *, selected_path: str = "SKILL.md") -> str:
    """Produce a concise per-hunk mismatch diagnosis for patch retry prompts."""
    if not patch.strip():
        return "Patch is empty."
    try:
        hunks = parse_patch_hunks(patch, selected_path=selected_path)
    except PatchApplyError as exc:
        return str(exc)

    lines = original.replace("\r\n", "\n").split("\n")
    reports: list[str] = []
    for idx, hunk in enumerate(hunks, start=1):
        pattern = hunk.context_and_deletes
        if not pattern:
            reports.append(f"Hunk {idx}: OK (pure insertion).")
            continue
        try:
            pos = _find_hunk_position(lines, hunk)
            reports.append(f"Hunk {idx}: OK (matched at line {pos + 1}).")
        except PatchApplyError:
            best_pos, best_score = _best_partial_match(lines, pattern)
            details = [f"Hunk {idx}: FAILED to locate context ({len(pattern)} lines)."]
            if best_pos >= 0:
                details.append(f"  Closest region at line {best_pos + 1} ({best_score}/{len(pattern)} lines matched):")
                for offset, expected in enumerate(pattern[:6]):
                    if best_pos + offset < len(lines):
                        actual = lines[best_pos + offset]
                        if actual != expected:
                            details.append(f"    expected: {expected!r}")
                            details.append(f"    actual:   {actual!r}")
            else:
                details.append(f"  First expected line not found: {pattern[0]!r}")
            reports.append("\n".join(details))
    return "\n\n".join(reports)


def apply_with_report(
    text: str,
    patch: str,
    path: str,
    limit: int,
    *,
    fallback: bool = True,
) -> ApplyReport:
    """Apply unified diff to ``text`` with optional Tier-3 intent fallback, honoring ``limit``."""
    hunks = parse_patch_hunks(patch, selected_path=path)
    if len(hunks) > limit:
        raise PatchApplyError(f"Over-budget patch: {len(hunks)} hunks exceeds edit budget {limit}")

    trailing_nl = text.endswith("\n")
    normalized = text.replace("\r\n", "\n")
    original_empty = not normalized.strip()
    work_lines = normalized.rstrip("\n").split("\n") if trailing_nl else normalized.split("\n")

    report = ApplyReport(text=text, hunks_total=len(hunks))
    for idx, hunk in enumerate(hunks, start=1):
        try:
            pos = _find_hunk_position(work_lines, hunk)
            work_lines = _apply_hunk_at(work_lines, hunk, pos)
            report.hunks_strict += 1
            continue
        except PatchApplyError as exc:
            tier1_err = str(exc)

        if fallback:
            intent_lines = _try_intent_apply(work_lines, hunk)
            if intent_lines is not None:
                work_lines = intent_lines
                report.hunks_intent += 1
                continue

        report.hunks_failed += 1
        report.fail_diagnostics.append(f"Hunk {idx}: {tier1_err}")

    if report.hunks_failed > 0:
        raise PatchApplyError("; ".join(report.fail_diagnostics))

    rendered = "\n".join(work_lines)
    if original_empty:
        rendered = rendered.lstrip("\n")
    if trailing_nl and not rendered.endswith("\n"):
        rendered += "\n"
    report.text = rendered
    return report


def apply(text: str, patch: str, path: str, limit: int, *, fallback: bool = True) -> str:
    """Apply a bounded unified diff to ``text`` and return the updated string."""
    report = apply_with_report(text, patch, path, limit, fallback=fallback)
    if not fallback and report.hunks_failed > 0:
        raise PatchApplyError("; ".join(report.fail_diagnostics))
    return report.text
