# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness component surface inspection, autotrigger repair, static validation, diff, and diversity."""

from __future__ import annotations

import difflib
import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

RESERVED_SCRIPTS = frozenset({"read_doc.py", "pack.py", "unpack.py"})

GRADER_VERDICT_MARKERS: tuple[str, ...] = (
    "deterministic_eval_summary",
    "deterministic_eval_result",
    "judge_scope_and_deterministic_status",
    "Judge findings on the rendered result",
    '"passed_count"',
    '"pass_rate"',
    '"test_pass_rate"',
)

_ALWAYS_ON_EXACT = frozenset(
    {
        "systemprompt.md",
        "guardrails.md",
        "LongTermMEMORY.md",
        "tool_descriptions/tool_guidance.md",
        "AGENTS.md",
    }
)
_SKILL_RE = re.compile(r"^(?:(?:\.agents/)?skills)/([a-z0-9][a-z0-9_\-]*)/SKILL\.md$")
_SKILL_PREFIX_RE = re.compile(r"^(?:(?:\.agents/)?skills)/([^/]+)/(.+)$")
_SKILL_SCRIPT_RE = re.compile(r"^(?:(?:\.agents/)?skills)/([a-z0-9][a-z0-9_\-]*)/scripts/[A-Za-z0-9_.\-]+$")
_SUBAGENT_RE = re.compile(r"^sub_agents/([a-z0-9][a-z0-9_\-]*)/AGENT\.md$")
_SUBAGENT_PREFIX_RE = re.compile(r"^sub_agents/([^/]+)/(.+)$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*$")
_SCRIPT_REF_RE = re.compile(r"(?:python3?\s+)((?:(?:\.agents/)?skills/[\w\-]+/)?(?:scripts|tools)/[\w.\-]+\.py)")
_BRACE_RE = re.compile(r"\{\{|\{%|\{#")
_HOOK_EVENTS = frozenset(
    {
        "PreToolUse",
        "PostToolUse",
        "PermissionRequest",
        "PreCompact",
        "PostCompact",
        "SessionStart",
        "SubagentStart",
        "SubagentStop",
        "UserPromptSubmit",
        "Stop",
    }
)


def decode_text_files(raw_files: Mapping[str, bytes | str]) -> dict[str, str]:
    """Decode bytes/str snapshot map into UTF-8 text mapping."""
    out: dict[str, str] = {}
    for path, content in sorted(raw_files.items()):
        if isinstance(content, bytes):
            out[path] = content.decode("utf-8", errors="replace")
        else:
            out[path] = str(content)
    return out


def normalize_rel_path(path: str) -> str:
    """Normalize a relative harness path without stripping dot-prefixed dirs like .agents/ or .codex/."""
    norm = str(path).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def is_always_on_path(path: str) -> bool:
    """Identify always-on prompt/instruction files across OpenCode, Codex, and CO-RSI layouts."""
    norm = normalize_rel_path(path)
    if norm in _ALWAYS_ON_EXACT:
        return True
    return norm.startswith("prompts/") and norm.endswith((".md", ".txt"))


def always_on_paths(files: Mapping[str, str]) -> list[str]:
    return sorted(path for path in files if is_always_on_path(path))


def always_on_body(files: Mapping[str, str]) -> str:
    return "\n\n".join(files.get(path, "") for path in always_on_paths(files))


def skill_entries(files: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return sorted ``(skill_name, rel_path)`` pairs for all SKILL.md components."""
    found: list[tuple[str, str]] = []
    for path in sorted(files):
        match = _SKILL_RE.fullmatch(path)
        if match:
            found.append((match.group(1), path))
    return found


def component_inventory(files: Mapping[str, str]) -> str:
    """Produce a concise one-line component census matching Harness^2 library metadata."""
    counts = {"skills": 0, "sub_agents": 0, "scripts": 0, "plugins": 0, "hooks": 0, "tools": 0}
    for path in sorted(files):
        if _SKILL_RE.fullmatch(path):
            counts["skills"] += 1
        elif _SUBAGENT_RE.fullmatch(path):
            counts["sub_agents"] += 1
        elif path.startswith("scripts/") and path.endswith(".py"):
            counts["scripts"] += 1
        elif path.startswith("plugin/") and path.endswith(".ts"):
            counts["plugins"] += 1
        elif PurePosixPath(normalize_rel_path(path)).name in {"hooks.json", "hook.json"}:
            counts["hooks"] += 1
        elif path.startswith("tools/") and path.endswith(".py"):
            counts["tools"] += 1
    always_chars = len(always_on_body(files))
    parts = [f"{v} {k}" for k, v in counts.items() if v] or ["always-on edits only"]
    return f"{', '.join(parts)}; {always_chars:,} always-on chars"


def find_grader_verdict_violation(
    files: Mapping[str, str],
    *,
    markers: Sequence[str] = GRADER_VERDICT_MARKERS,
) -> str | None:
    """Return an actionable error string if any filename or text carries a grader verdict marker."""
    for path, content in sorted(files.items()):
        for marker in markers:
            if marker in path:
                return f"path {path!r} contains forbidden grader-verdict marker {marker!r}"
            if marker in content:
                return f"file {path!r} contains forbidden grader-verdict marker {marker!r}"
    return None


def check_text_for_grader_verdicts(text: str, *, label: str = "context") -> None:
    """Raise ValueError if a prompt context contains forbidden grader verdict markers."""
    for marker in GRADER_VERDICT_MARKERS:
        if marker in text:
            raise ValueError(f"{label} contains forbidden grader-verdict marker {marker!r}")


def _is_codex_layout(files: Mapping[str, str]) -> bool:
    return any(
        path == "AGENTS.md" or path.startswith((".agents/skills/", ".codex/"))
        for path in files
    )


def _matches_any_glob(path: str, patterns: Sequence[str]) -> bool:
    norm = normalize_rel_path(path)
    for pattern in patterns:
        pat = normalize_rel_path(str(pattern))
        if not pat:
            continue
        if fnmatch.fnmatch(norm, pat):
            return True
        if pat.endswith("/**") and norm.startswith(pat[:-2]):
            return True
    return False


def _path_is_editable(
    path: str,
    editable_set: set[str],
    editable_patterns: Sequence[str],
    *,
    readonly_patterns: Sequence[str] = (),
    no_access_patterns: Sequence[str] = (),
) -> bool:
    norm = normalize_rel_path(path)
    if _matches_any_glob(norm, no_access_patterns) or _matches_any_glob(norm, readonly_patterns):
        return False
    if norm in editable_set:
        return True
    return _matches_any_glob(norm, editable_patterns)


def _choose_autotrigger_target(
    files: Mapping[str, str],
    editable_set: set[str],
    editable_patterns: Sequence[str] = (),
    *,
    readonly_patterns: Sequence[str] = (),
    no_access_patterns: Sequence[str] = (),
) -> str | None:
    norm_editable = {normalize_rel_path(path) for path in editable_set}
    for preferred in ("guardrails.md", "systemprompt.md", "AGENTS.md", "prompts/system.md"):
        if _path_is_editable(
            preferred,
            norm_editable,
            editable_patterns,
            readonly_patterns=readonly_patterns,
            no_access_patterns=no_access_patterns,
        ) and (preferred in files or not always_on_paths(files)):
            return preferred
    for path in always_on_paths(files):
        if _path_is_editable(
            path,
            norm_editable,
            editable_patterns,
            readonly_patterns=readonly_patterns,
            no_access_patterns=no_access_patterns,
        ):
            return path
    return None


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Parse YAML frontmatter (or leading key: value lines) without matching across empty newlines."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, min(len(lines), 80)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            block = "\n".join(lines[1:end_idx])
            try:
                loaded = yaml.safe_load(block)
            except yaml.YAMLError:
                loaded = None
            if isinstance(loaded, Mapping):
                out: dict[str, str] = {}
                for key, val in loaded.items():
                    if isinstance(key, str) and val is not None:
                        sval = str(val).strip()
                        if sval:
                            out[key.strip().lower()] = sval
                return out

    fallback: dict[str, str] = {}
    for line in lines[:25]:
        match = re.match(r"^([A-Za-z0-9_-]+):[ \t]*(.+)$", line)
        if not match:
            continue
        key = match.group(1).strip().lower()
        raw_val = match.group(2).strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
            raw_val = raw_val[1:-1].strip()
        if raw_val:
            fallback[key] = raw_val
    return fallback


def autotrigger_missing_skills(
    files: Mapping[str, str],
    editable_paths: Sequence[str],
    *,
    editable_patterns: Sequence[str] = (),
    readonly_patterns: Sequence[str] = (),
    no_access_patterns: Sequence[str] = (),
    changed_paths: Sequence[str] | set[str] | None = None,
    always_on_max_chars: int = 24000,
) -> tuple[dict[str, str], list[str]]:
    """Append missing skill trigger lines to an editable always-on file when within char budget."""
    editable_set = {normalize_rel_path(path) for path in editable_paths}
    target = _choose_autotrigger_target(
        files,
        editable_set,
        editable_patterns,
        readonly_patterns=readonly_patterns,
        no_access_patterns=no_access_patterns,
    )
    if target is None:
        return {}, []
    changed_set = {normalize_rel_path(path) for path in changed_paths} if changed_paths is not None else None
    working = dict(files)
    body = always_on_body(working)
    repaired: list[str] = []
    for name, rel in skill_entries(working):
        if changed_set is not None and normalize_rel_path(rel) not in changed_set:
            continue
        if name in body:
            continue
        fm = _parse_frontmatter(working.get(rel, ""))
        desc = fm.get("description", "").rstrip(".") or f"the {name} workflow applies"
        if rel.startswith(".agents/skills/"):
            line = f"- When {desc}, read .agents/skills/{name}/SKILL.md and follow it.\n"
        else:
            line = f"- When {desc}, load the `{name}` skill.\n"
        if len(body) + len(line) + 2 > always_on_max_chars:
            continue
        current = working.get(target, "")
        working[target] = (current.rstrip() + "\n" + line) if current.strip() else line
        body = always_on_body(working)
        repaired.append(name)
    if not repaired:
        return {}, []
    return {target: working.get(target, "")}, repaired


def _validate_python(path: str, src: str, errors: list[str]) -> None:
    try:
        compile(src, path, "exec")
    except (SyntaxError, ValueError) as exc:
        if isinstance(exc, SyntaxError):
            detail = f"{type(exc).__name__}: {exc.msg} (line {exc.lineno})"
        else:
            detail = f"{type(exc).__name__}: {exc}"
        errors.append(f"{path} does not compile: {detail[:180]}")


def _validate_hooks_json(path: str, src: str, errors: list[str]) -> None:
    try:
        doc = json.loads(src)
    except json.JSONDecodeError as exc:
        errors.append(f"{path} is not valid JSON: {exc}")
        return
    if PurePosixPath(normalize_rel_path(path)).name not in {"hooks.json", "hook.json"}:
        return
    if not isinstance(doc, dict):
        errors.append(f"{path} must be a JSON object")
        return
    hooks = doc.get("hooks")
    if hooks is None:
        errors.append(f"{path}: missing required top-level 'hooks' mapping of event name to matcher list")
        return
    if not isinstance(hooks, dict) or not hooks:
        errors.append(f"{path}: 'hooks' must be a nonempty mapping of event name to matcher list")
        return
    for event, entries in hooks.items():
        if event not in _HOOK_EVENTS:
            errors.append(f"{path}: unknown hook event {event!r}; expected one of {sorted(_HOOK_EVENTS)}")
            continue
        if not isinstance(entries, list):
            errors.append(f"{path}: {event} must be a list of matcher entries")
            continue
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                errors.append(f"{path}: {event}[{idx}] requires a 'hooks' list")
                continue
            for hook in entry.get("hooks", ()):
                if not isinstance(hook, dict) or hook.get("type") != "command":
                    errors.append(f"{path}: {event}[{idx}] hook entries must declare type='command'")
                elif not str(hook.get("command") or "").strip():
                    errors.append(f"{path}: {event}[{idx}] hook entry has empty 'command'")


def _validate_skills(
    files: Mapping[str, str],
    *,
    changed_paths: set[str],
    before_body: str,
    body: str,
    can_edit_always_on: bool = True,
    errors: list[str],
) -> None:
    has_always_on = bool(always_on_paths(files))
    for name, rel in skill_entries(files):
        if rel not in changed_paths:
            if has_always_on and name in before_body and name not in body:
                errors.append(
                    f"edit removed always-on trigger for existing skill '{name}'; keep a trigger referencing `{name}`"
                )
            continue
        fm = _parse_frontmatter(files.get(rel, ""))
        if not fm.get("description"):
            errors.append(f"{rel} must include a non-empty YAML frontmatter `description:`")
        fm_name = fm.get("name", "")
        if rel.startswith(".agents/skills/"):
            if fm_name and fm_name != name:
                errors.append(f"{rel} frontmatter `name: {fm_name}` does not match directory `{name}`")
        elif fm_name != name:
            errors.append(f"{rel} must include frontmatter `name: {name}` matching its directory")
        if has_always_on and can_edit_always_on and name not in body:
            errors.append(
                f"skill '{name}' is not named in always-on instructions; add a trigger line referencing `{name}`"
            )


def _validate_surface_paths(changed_paths: set[str], errors: list[str]) -> None:
    for rel in sorted(changed_paths):
        skill_match = _SKILL_PREFIX_RE.fullmatch(rel)
        if skill_match:
            skill_dir, rest = skill_match.group(1), skill_match.group(2)
            if not _NAME_RE.fullmatch(skill_dir):
                errors.append(
                    f"{rel}: skill directory name {skill_dir!r} must use lowercase letters, digits, `_`, or `-`"
                )
            elif rest != "SKILL.md" and not _SKILL_SCRIPT_RE.fullmatch(rel):
                if rest.endswith(".py"):
                    errors.append(
                        f"{rel} is off the editable surface; place skill helpers under `skills/{skill_dir}/scripts/`"
                    )
            continue
        sub_match = _SUBAGENT_PREFIX_RE.fullmatch(rel)
        if sub_match:
            sub_dir = sub_match.group(1)
            if not _NAME_RE.fullmatch(sub_dir):
                errors.append(
                    f"{rel}: subagent directory name {sub_dir!r} must use lowercase letters, digits, `_`, or `-`"
                )


def _validate_script_refs(
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    changed_paths: set[str],
    errors: list[str],
) -> None:
    existing = set(after_files)
    removed = set(before_files) - existing
    for rel in sorted(after_files):
        if not (is_always_on_path(rel) or _SKILL_RE.fullmatch(rel)):
            continue
        src = after_files.get(rel, "")
        for ref in _SCRIPT_REF_RE.findall(src):
            if Path(ref).name in RESERVED_SCRIPTS:
                continue
            if ref not in existing and (rel in changed_paths or ref in removed):
                errors.append(f"{rel} invokes `{ref}` which does not exist in the harness")


def validate_candidate_tree(
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    config: Mapping[str, Any],
    *,
    editable_paths: Sequence[str] | None = None,
    editable_patterns: Sequence[str] = (),
    readonly_patterns: Sequence[str] = (),
    no_access_patterns: Sequence[str] = (),
) -> list[str]:
    """Run Harness^2 static invariants on a proposed candidate tree; return list of error strings."""
    errors: list[str] = []
    changed = {
        path
        for path in set(before_files) | set(after_files)
        if before_files.get(path) != after_files.get(path) and path in after_files
    }
    body = always_on_body(after_files)
    max_chars = int(config.get("always_on_max_chars", 24000))
    if len(body) > max_chars:
        errors.append(
            f"always-on instructions total {len(body)} chars, exceeding always_on_max_chars={max_chars}"
        )

    if "AGENTS.md" in before_files and not after_files.get("AGENTS.md", "").strip():
        errors.append("AGENTS.md must not be emptied or deleted")

    if bool(config.get("forbid_template_braces", False)):
        for path in always_on_paths(after_files):
            if path in changed:
                match = _BRACE_RE.search(after_files.get(path, ""))
                if match:
                    errors.append(f"{path} contains disallowed Jinja brace syntax {match.group(0)!r}")

    has_scope_info = (
        editable_paths is not None
        or bool(editable_patterns)
        or bool(readonly_patterns)
        or bool(no_access_patterns)
    )
    can_edit_always_on = (
        True
        if not has_scope_info
        else _choose_autotrigger_target(
            after_files,
            set(editable_paths or ()),
            editable_patterns,
            readonly_patterns=readonly_patterns,
            no_access_patterns=no_access_patterns,
        )
        is not None
    )

    if bool(config.get("verify_skill_frontmatter", True)):
        _validate_surface_paths(changed, errors)
        _validate_skills(
            after_files,
            changed_paths=changed,
            before_body=always_on_body(before_files),
            body=body,
            can_edit_always_on=can_edit_always_on,
            errors=errors,
        )

    codex_layout = _is_codex_layout(after_files)
    for rel in sorted(changed):
        if _SUBAGENT_RE.fullmatch(rel):
            fm = _parse_frontmatter(after_files.get(rel, ""))
            if not codex_layout and fm.get("mode") != "subagent":
                errors.append(f"{rel} must include frontmatter `mode: subagent`")
            if not fm.get("description"):
                errors.append(f"{rel} must include frontmatter `description:`")

    if bool(config.get("verify_python_syntax", True)):
        for rel in sorted(changed):
            if rel.endswith(".py"):
                _validate_python(rel, after_files.get(rel, ""), errors)

    if bool(config.get("verify_json_and_hooks", True)):
        for rel in sorted(changed):
            if rel.endswith(".json"):
                _validate_hooks_json(rel, after_files.get(rel, ""), errors)

    if bool(config.get("verify_script_refs", True)):
        _validate_script_refs(before_files, after_files, changed, errors)

    if bool(config.get("forbid_grader_verdicts", True)):
        changed_map = {rel: after_files.get(rel, "") for rel in changed}
        violation = find_grader_verdict_violation(changed_map)
        if violation:
            errors.append(violation)

    return errors


def diff_summary(before_files: Mapping[str, str], after_files: Mapping[str, str]) -> dict[str, Any]:
    """Compute added/removed/modified paths and always-on character delta."""
    before_keys = set(before_files)
    after_keys = set(after_files)
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    modified = sorted(path for path in before_keys & after_keys if before_files.get(path) != after_files.get(path))
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "changed": bool(added or removed or modified),
        "always_on_char_delta": len(always_on_body(after_files)) - len(always_on_body(before_files)),
    }


def build_unified_diff(
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    *,
    from_label: str = "base",
    to_label: str = "candidate",
    max_chars: int = 4000,
) -> str:
    """Build bounded unified diff text between two harness file trees."""
    file_blocks: list[str] = []
    for path in sorted(set(before_files) | set(after_files)):
        in_before = path in before_files
        in_after = path in after_files
        old_text = before_files.get(path, "")
        new_text = after_files.get(path, "")
        if in_before and in_after and old_text == new_text:
            continue
        if not in_before and not new_text:
            file_blocks.append(f"--- /dev/null\n+++ {to_label}/{path}\n@@ -0,0 +0,0 @@ (empty file created)")
            continue
        if not in_after and not old_text:
            file_blocks.append(f"--- {from_label}/{path}\n+++ /dev/null\n@@ -0,0 +0,0 @@ (empty file deleted)")
            continue
        raw_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"{from_label}/{path}" if in_before else "/dev/null",
                tofile=f"{to_label}/{path}" if in_after else "/dev/null",
            )
        )
        normalized: list[str] = []
        for line in raw_lines:
            if line.endswith("\n"):
                normalized.append(line)
            else:
                normalized.append(line + "\n\\ No newline at end of file\n")
        if normalized:
            file_blocks.append("".join(normalized).rstrip("\n"))
    rendered = "\n".join(file_blocks).strip()
    if not rendered:
        return "(no changes relative to baseline)"
    if len(rendered) > max_chars:
        return rendered[:max_chars] + "\n...[diff truncated]"
    return rendered


def tree_diversity(trees: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """Compute pairwise line-Jaccard similarity across final candidate trees."""
    names = sorted(trees)
    if len(names) < 2:
        return {"n": len(names), "n_distinct": len(names), "mean_line_jaccard": 1.0}

    def _line_set(tree: Mapping[str, str]) -> set[str]:
        collected: set[str] = set()
        for rel, content in tree.items():
            for line in content.splitlines():
                if line.strip():
                    collected.add(f"{rel}:{line}")
        return collected

    sets = {name: _line_set(trees.get(name, {})) for name in names}
    sims: list[float] = []
    for i, first in enumerate(names):
        next_idx = i + 1
        for second in names[next_idx:]:
            set_a = sets.get(first, set())
            set_b = sets.get(second, set())
            union = set_a | set_b
            sims.append(len(set_a & set_b) / len(union) if union else 1.0)
    distinct = len({tuple(sorted(trees.get(name, {}).items())) for name in names})
    return {
        "n": len(names),
        "n_distinct": distinct,
        "mean_line_jaccard": round(sum(sims) / len(sims), 4) if sims else 1.0,
    }
