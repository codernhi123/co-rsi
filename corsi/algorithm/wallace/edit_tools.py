# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI's five checked edit tools over an in-memory DeepAgent or LiteAgent candidate workspace."""

from __future__ import annotations

import asyncio
import keyword
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .changes import DEFAULT_SECTION_PRIORITY, HarnessChange, apply_changes, normalize_skill_relpath, virtual_path_for
from .checks import VerificationCheck, package_checks
from .surfaces import CODE_SURFACES, SURFACE_NAMES, HarnessSurfaces, SkillItem, read_surfaces

if TYPE_CHECKING:
    from openjiuwen.core.foundation.tool import LocalFunction

WRITE_TOOL = "write_draft"
EDIT_TOOL = "edit_draft"
COMMIT_TOOL = "commit_draft"
REMOVE_TOOL = "remove_harness_item"
READ_TOOL = "read_harness_item"

_SKILL_FILE = "SKILL.md"
_PATH_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_LITEAGENT_SKILL_NAME = re.compile(r"[A-Za-z0-9_-]+")
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(10)), *(f"lpt{n}" for n in range(10))}
)
_DEEPAGENT_TAKEN_SECTIONS = frozenset({"identity", "skills"})


@dataclass(frozen=True, slots=True)
class Draft:
    """One immutable draft and the static checks it failed when created."""

    id: str
    change: HarnessChange
    file: str
    failures: tuple[str, ...] = ()
    edited_from: str = ""


def _normalize_quotes(text: str) -> str:
    return text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')


def _strip_trailing_whitespace(text: str) -> str:
    return "\n".join(line.rstrip(" \t") for line in text.split("\n"))


def replace_exact(text: str, old: str, new: str, *, replace_all: bool = False, markdown: bool = False) -> str:
    """Replace ``old`` with ``new`` in ``text`` with quote tolerance and uniqueness check."""
    if old == new:
        raise ValueError("old_string and new_string are identical; no changes would be made")
    if not markdown:
        new = _strip_trailing_whitespace(new)
    match = old
    if old not in text:
        norm_text = _normalize_quotes(text)
        norm_old = _normalize_quotes(old)
        index = norm_text.find(norm_old)
        if index == -1:
            raise LookupError("old_string not found")
        stop = index + len(old)
        match = text[index:stop]
    count = text.count(match)
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string matches {count} times; give more surrounding text to make it unique, "
            "or set replace_all to replace every match"
        )
    return text.replace(match, new) if replace_all else text.replace(match, new, 1)


def _check_name_part(part: str, what: str) -> None:
    if not _PATH_PART.fullmatch(part) or part.endswith(".") or ".draft-" in part:
        raise ValueError(
            f"{what} {part!r} may hold only letters, digits, '_', '-' and '.', "
            "must start with a letter, a digit or '_', and must not end with '.'"
        )
    if part.split(".")[0].lower() in _RESERVED_NAMES:
        raise ValueError(f"{what} {part!r} is a reserved device name")


def render_skill_text(skill: SkillItem) -> str:
    """Render all files of a skill, SKILL.md first."""
    ordered = sorted(skill.files, key=lambda key: (0 if key == _SKILL_FILE else 1, key))
    blocks = []
    for rel in ordered:
        blocks.append(f'<skill_file path="{rel}">\n{skill.files.get(rel, "")}\n</skill_file>')
    for rel, size in sorted(skill.other_files.items()):
        blocks.append(f'<skill_file path="{rel}" binary_bytes="{size}" />')
    return "\n\n".join(blocks)


def _render_check(check: VerificationCheck, role: str) -> str:
    if not check.name:
        return str(check.error)
    kind, _, rest = check.name.partition(":")
    if rest == role:
        rest = ""
    elif rest.startswith((f"{role}:", f"{role}/")):
        start = len(role) + 1
        rest = rest[start:]
    return f"{kind}:{rest}: {check.error}" if rest else f"{kind}: {check.error}"


class CandidateEditor:
    """Manages drafts, immediate whole-package static checks, and one-commit-per-item discipline."""

    def __init__(
        self,
        files: Mapping[str, bytes],
        *,
        allowed_surfaces: Sequence[str] = SURFACE_NAMES,
        max_item_chars: int = 12_000,
        known_task_ids: Iterable[str] = (),
        package_root: str = "",
        layout: str = "auto",
        resource_policy: str = "code",
        role: str = "candidate",
        editable_predicate: Any = None,
    ) -> None:
        self._initial_files = dict(files)
        self.files = dict(files)
        self.package_root = package_root
        self.resource_policy = resource_policy
        self.role = role
        self._editable_predicate = editable_predicate
        self.surfaces: HarnessSurfaces = read_surfaces(self.files, package_root=package_root, layout=layout)
        self.layout = self.surfaces.layout
        self.allowed_surfaces = tuple(allowed_surfaces)
        self.max_item_chars = max_item_chars
        self.known_task_ids = set(known_task_ids)
        self.round = 0
        self.edits: list[dict[str, Any]] = []
        self.drafts: dict[str, Draft] = {}
        self._draft_counter = 0
        self._pending_skill_files: dict[str, dict[str, str]] = {}
        self._lock = asyncio.Lock()

    def changed_rails(self, candidate_files: Mapping[str, bytes]) -> set[str]:
        prefix = f"{self.package_root.strip('/')}/" if self.package_root.strip("/") else ""
        prefix_len = len(prefix)
        return {
            path[prefix_len:] if prefix and path.startswith(prefix) else path
            for path, raw in candidate_files.items()
            if path.endswith(".py") and self._initial_files.get(path) != raw
        }

    def changed_items(self) -> list[tuple[str, str]]:
        seen: list[tuple[str, str]] = []
        for edit in self.edits:
            pair = (str(edit.get("surface")), str(edit.get("name")))
            if pair not in seen:
                seen.append(pair)
        return seen

    def current_changes(self) -> list[tuple[str, str, str | None]]:
        """Current committed changes for research subagents' CandidateChangesRail."""
        changes: list[tuple[str, str, str | None]] = []
        for surface, name in self.changed_items():
            if name in self.surfaces.names(surface):
                changes.append((surface, name, self.read(surface=surface, name=name)))
            else:
                changes.append((surface, name, None))
        return changes

    def draft_records(self) -> list[dict[str, Any]]:
        return [
            dict(
                draft=draft.id,
                operation=draft.change.operation,
                surface=draft.change.surface,
                name=draft.change.name,
                path=draft.change.path,
                file=draft.file,
                chars=len(draft.change.text),
                failures=list(draft.failures),
                edited_from=draft.edited_from,
            )
            for draft in self.drafts.values()
        ]

    def _scope_errors(self, candidate_files: Mapping[str, bytes]) -> list[str]:
        if self._editable_predicate is None:
            return []
        errors: list[str] = []
        for path in sorted(set(self.files) | set(candidate_files)):
            if self.files.get(path) == candidate_files.get(path):
                continue
            if not self._editable_predicate(path):
                errors.append(f"path {path!r} is outside editable scope")
        return errors

    def apply_to_workspace(self, workspace) -> list[str]:
        """Write net committed file additions, modifications, and deletions to CandidateWorkspace."""
        access_fn = getattr(workspace, "access", None)
        changed_paths: list[str] = []
        for path in sorted(set(self._initial_files) | set(self.files)):
            old = self._initial_files.get(path)
            new = self.files.get(path)
            if old == new:
                continue
            if callable(access_fn) and access_fn(path) != "editable":
                continue
            if new is None:
                workspace.delete(path)
            else:
                workspace.write_bytes(path, new)
            changed_paths.append(path)
        return changed_paths

    # -- the five edit calls --------------------------------------------------

    async def write(self, raw: dict[str, Any]) -> str:
        async with self._lock:
            text = str(raw.get("text") or "")
            if not text.strip():
                return f"Not drafted: text is empty; use {REMOVE_TOOL} to remove an item"
            if len(text) > self.max_item_chars:
                return f"Not drafted: text has {len(text):,} characters; limit is {self.max_item_chars:,}"
            return self._new_draft(raw, text)

    async def edit(self, raw: dict[str, Any]) -> str:
        async with self._lock:
            try:
                key = str(raw.get("draft") or "").strip()
                source = self._find_draft(key)
                if source.edited_from:
                    raise ValueError(
                        f"draft {key} was made by {EDIT_TOOL} (from draft {source.edited_from}), and a draft made "
                        f"by {EDIT_TOOL} cannot be edited again: no two edits in a row. Write the whole text with "
                        f"{WRITE_TOOL}, or edit draft {source.edited_from}"
                    )
                new_string = str(raw.get("new_string") or "")
                if len(new_string) > self.max_item_chars:
                    raise ValueError(f"new_string has {len(new_string):,} characters; limit is {self.max_item_chars:,}")
                old_string = str(raw.get("old_string") or "")
                if not old_string:
                    raise ValueError(f"old_string is empty; write a whole new text with {WRITE_TOOL}")
                change = source.change
                is_md = change.surface == "prompt_section" or change.path.lower().endswith((".md", ".mdx"))
                try:
                    text = replace_exact(
                        change.text,
                        old_string,
                        new_string,
                        replace_all=bool(raw.get("replace_all")),
                        markdown=is_md,
                    )
                except LookupError:
                    raise ValueError(
                        f"old_string is not in draft {key}; give its exact text (read it with {READ_TOOL}, draft {key})"
                    ) from None
                if not text.strip():
                    raise ValueError(f"edited text is empty; use {REMOVE_TOOL} to remove an item")
            except ValueError as exc:
                return f"Not drafted: {exc}"
            is_new = change.name not in self.surfaces.names(change.surface)
            address = dict(
                surface=change.surface,
                name=change.name,
                path=change.path,
                priority=change.priority if is_new else None,
            )
            return self._new_draft(address, text, edited_from=key)

    async def commit(self, raw: dict[str, Any]) -> str:
        async with self._lock:
            try:
                explanation = self._check_explanation(raw)
                key = str(raw.get("draft") or "").strip()
                draft = self._find_draft(key)
                if draft.failures:
                    raise ValueError(
                        f"draft {key} fails its checks; fix it with {EDIT_TOOL} or {WRITE_TOOL}, "
                        "then commit the new draft"
                    )
                change = draft.change
                self._check_unchanged(change.surface, change.name, change.path)
                is_new_skill = change.surface == "skill" and change.name not in self.surfaces.names("skill")
                if is_new_skill and change.path and change.path != _SKILL_FILE:
                    raise ValueError(
                        f"commit {_SKILL_FILE} for new skill {change.name!r} before committing {change.path!r}"
                    )
                candidate_files = apply_changes(
                    self.files,
                    self.surfaces,
                    [change],
                    package_root=self.package_root,
                    editable_predicate=self._editable_predicate,
                )
                scope_errs = self._scope_errors(candidate_files)
                if scope_errs:
                    raise ValueError("; ".join(scope_errs))
                checks = package_checks(
                    self.role,
                    candidate_files,
                    package_root=self.package_root,
                    layout=self.layout,
                    policy=self.resource_policy,
                    changed_rails=self.changed_rails(candidate_files),
                )
                if checks:
                    reasons = "; ".join(_render_check(chk, self.role) for chk in checks)
                    raise ValueError(f"candidate fails checks with this commit: {reasons}")
            except (ValueError, KeyError) as exc:
                return f"Not committed: {exc}"
            self.files = candidate_files
            self.surfaces = read_surfaces(self.files, package_root=self.package_root, layout=self.layout)
            targets = self._target_tasks(raw)
            record: dict[str, Any] = dict(
                round=self.round,
                tool=COMMIT_TOOL,
                operation=change.operation,
                surface=change.surface,
                name=change.name,
                path=change.path,
                draft=draft.id,
                target_task_ids=targets,
                explanation=explanation,
            )
            if change.priority is not None:
                record["priority"] = change.priority
            self.edits.append(record)
            return f"Committed {draft.id} ({change.operation} {change.surface} {change.name!r}, file {draft.file})."

    async def remove(self, raw: dict[str, Any]) -> str:
        async with self._lock:
            try:
                explanation = self._check_explanation(raw)
                surface, name, path = self._address(raw, existing=True, path_required=False)
                if path == _SKILL_FILE:
                    raise ValueError(f"a skill needs its {_SKILL_FILE}; leave path empty to remove the whole skill")
                if surface == "skill" and path:
                    skill = self.surfaces.skill(name)
                    if path not in skill.files and path not in skill.other_files:
                        raise ValueError(f"skill {name!r} has no file {path!r}")
                self._check_unchanged(surface, name, path)
                change = HarnessChange(surface=surface, operation="remove", name=name, path=path)
                candidate_files = apply_changes(
                    self.files,
                    self.surfaces,
                    [change],
                    package_root=self.package_root,
                    editable_predicate=self._editable_predicate,
                )
                scope_errs = self._scope_errors(candidate_files)
                if scope_errs:
                    raise ValueError("; ".join(scope_errs))
                checks = package_checks(
                    self.role,
                    candidate_files,
                    package_root=self.package_root,
                    layout=self.layout,
                    policy=self.resource_policy,
                    changed_rails=self.changed_rails(candidate_files),
                )
                if checks:
                    reasons = "; ".join(_render_check(chk, self.role) for chk in checks)
                    raise ValueError(f"candidate fails checks after removal: {reasons}")
            except (ValueError, KeyError) as exc:
                return f"Not removed: {exc}"
            self.files = candidate_files
            self.surfaces = read_surfaces(self.files, package_root=self.package_root, layout=self.layout)
            targets = self._target_tasks(raw)
            self.edits.append(
                dict(
                    round=self.round,
                    tool=REMOVE_TOOL,
                    operation="remove",
                    surface=surface,
                    name=name,
                    path=path,
                    target_task_ids=targets,
                    explanation=explanation,
                )
            )
            where = f" file {path!r} of" if path else ""
            return f"Removed{where} {surface} {name!r}."

    def read(self, surface: str = "", name: str = "", path: str = "", draft: str = "") -> str:
        if draft.strip():
            found = self.drafts.get(draft.strip())
            if found is None:
                return f"No draft {draft.strip()!r}."
            return found.change.text
        surface = surface.strip()
        name = name.strip()
        path = normalize_skill_relpath(path) if path.strip() else ""
        if not surface:
            lines = []
            for surf in SURFACE_NAMES:
                names = ", ".join(self.surfaces.names(surf)) or "(none)"
                lines.append(f"{surf}: {names}")
            return "\n".join(lines)
        if surface not in SURFACE_NAMES:
            return f"No surface {surface!r}; surfaces are: {', '.join(SURFACE_NAMES)}."
        if not name:
            names = ", ".join(self.surfaces.names(surface)) or "(none)"
            return f"{surface} items: {names}"
        try:
            if surface == "prompt_section":
                return self.surfaces.section(name).text
            if surface in CODE_SURFACES:
                return self.surfaces.code_item(surface, name).text
            skill = self.surfaces.skill(name)
            if not path:
                return render_skill_text(skill)
            if path in skill.files:
                return skill.files.get(path, "")
            if path in skill.other_files:
                return f"Skill {name!r} file {path!r} is binary ({skill.other_files.get(path)} bytes)."
            return f"Skill {name!r} has no file {path!r}; files: {', '.join(sorted(skill.files))}"
        except KeyError as exc:
            return f"Not found: {exc.args[0]}"

    # -- internals ------------------------------------------------------------

    def _new_draft(self, raw: dict[str, Any], text: str, *, edited_from: str = "") -> str:
        try:
            surface, name, path = self._address(raw, existing=False, path_required=True)
            priority = raw.get("priority")
            if priority is not None:
                if surface != "prompt_section":
                    raise ValueError("priority applies to prompt_section only")
                if isinstance(priority, bool) or not isinstance(priority, int):
                    raise ValueError("priority must be an integer")
            existing = name in self.surfaces.names(surface)
            if surface == "skill" and existing and path:
                skill = self.surfaces.skill(name)
                if path in skill.other_files:
                    raise ValueError(f"skill {name!r} file {path!r} is binary and cannot be overwritten with text")
                op = "modify" if path in skill.files else "add"
            elif surface == "skill" and not existing:
                op = "add"
            else:
                op = "modify" if existing else "add"
            change = HarnessChange(surface=surface, operation=op, name=name, text=text, path=path, priority=priority)
            for earlier in self.drafts.values():
                if earlier.change == change:
                    raise ValueError(f"draft {earlier.id} already holds this exact change")
        except ValueError as exc:
            return f"Not drafted: {exc}"

        failures = self._check_draft(change)
        self._draft_counter += 1
        draft_id = f"d{self._draft_counter}"
        vpath = virtual_path_for(change, self.layout)
        draft = Draft(id=draft_id, change=change, file=vpath, failures=tuple(failures), edited_from=edited_from)
        self.drafts[draft_id] = draft
        if surface == "skill" and not existing:
            self._pending_skill_files.setdefault(name, {})[path or _SKILL_FILE] = text
        if failures:
            bullet = "\n".join(f"- {item}" for item in failures)
            return f"Draft {draft_id} saved ({vpath}), FAILED checks:\n{bullet}"
        return f"Draft {draft_id} saved ({vpath}); all checks passed. Ready to commit with {COMMIT_TOOL}."

    def _check_draft(self, change: HarnessChange) -> list[str]:
        preview_changes = [change]
        # For a helper file in an uncommitted new skill, include its latest drafted SKILL.md so checks see a full skill.
        if change.surface == "skill" and change.name not in self.surfaces.names("skill"):
            if change.path and change.path != _SKILL_FILE:
                skill_md = self._pending_skill_files.get(change.name, {}).get(_SKILL_FILE)
                if skill_md is not None:
                    preview_changes = [
                        HarnessChange(
                            surface="skill", operation="add", name=change.name, text=skill_md, path=_SKILL_FILE
                        ),
                        change,
                    ]
        try:
            candidate_files = apply_changes(
                self.files,
                self.surfaces,
                preview_changes,
                package_root=self.package_root,
                editable_predicate=self._editable_predicate,
            )
        except (ValueError, KeyError) as exc:
            return [str(exc)]
        scope_errs = self._scope_errors(candidate_files)
        if scope_errs:
            return scope_errs
        failed = package_checks(
            self.role,
            candidate_files,
            package_root=self.package_root,
            layout=self.layout,
            policy=self.resource_policy,
            changed_rails=self.changed_rails(candidate_files),
        )
        return [_render_check(chk, self.role) for chk in failed]

    def _find_draft(self, draft_id: str) -> Draft:
        if not draft_id or draft_id not in self.drafts:
            raise ValueError(f"unknown draft {draft_id!r}")
        return self.drafts.get(draft_id)

    @staticmethod
    def _check_explanation(raw: Mapping[str, Any]) -> str:
        explanation = str(raw.get("explanation") or "").strip()
        if not explanation:
            raise ValueError("explanation is required and must not be empty")
        return explanation

    def _target_tasks(self, raw: Mapping[str, Any]) -> list[str]:
        raw_targets = raw.get("target_task_ids")
        if not isinstance(raw_targets, list):
            return []
        result = []
        for item in raw_targets:
            tid = str(item).strip()
            if tid and (not self.known_task_ids or tid in self.known_task_ids):
                result.append(tid)
        return result

    def _check_unchanged(self, surface: str, name: str, path: str) -> None:
        for edit in self.edits:
            if edit.get("round") != self.round:
                continue
            if edit.get("surface") != surface or edit.get("name") != name:
                continue
            same_target = surface != "skill" or not path or edit.get("path") in ("", path)
            if same_target:
                raise ValueError(
                    f"{surface} {name!r} was already changed in this round; each item may be changed only once"
                )

    def _address(self, raw: Mapping[str, Any], *, existing: bool, path_required: bool) -> tuple[str, str, str]:
        surface = str(raw.get("surface") or "").strip()
        if surface not in self.allowed_surfaces:
            raise ValueError(f"surface {surface!r} is not editable; allowed: {', '.join(self.allowed_surfaces)}")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError("name is required")
        _check_name_part(name, "name")
        if surface == "prompt_section" and self.layout == "deepagent" and name in _DEEPAGENT_TAKEN_SECTIONS:
            raise ValueError(f"prompt section name {name!r} is reserved")
        if surface in CODE_SURFACES and self.layout == "deepagent":
            if not name.isidentifier() or keyword.iskeyword(name):
                raise ValueError(f"{surface} name {name!r} must be a valid Python class name")
        if surface in CODE_SURFACES and self.layout == "liteagent":
            if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("_"):
                raise ValueError(f"{surface} name {name!r} must be a public Python module name")
            if surface == "tool" and name in ("files", "shell", "web"):
                raise ValueError(f"tool name {name!r} is reserved by LiteAgent")
            if surface == "rail" and name in ("skills", "subagents", "jev_gate"):
                raise ValueError(f"rail name {name!r} is reserved by LiteAgent")
        if surface == "skill" and self.layout == "liteagent":
            if not _LITEAGENT_SKILL_NAME.fullmatch(name):
                raise ValueError(f"LiteAgent skill name {name!r} must match [A-Za-z0-9_-]+ (no dots)")
        if existing and name not in self.surfaces.names(surface):
            raise ValueError(f"no existing {surface} named {name!r}")
        raw_path = str(raw.get("path") or "").strip()
        if surface != "skill":
            if raw_path:
                raise ValueError("path is only for skill files")
            return surface, name, ""
        if self.layout == "liteagent":
            if raw_path and raw_path != _SKILL_FILE:
                raise ValueError(
                    f"LiteAgent skills only support {_SKILL_FILE} (read_skill cannot load sibling file {raw_path!r})"
                )
            return surface, name, _SKILL_FILE if path_required else ""
        if not raw_path:
            return surface, name, _SKILL_FILE if path_required else ""
        cleaned = normalize_skill_relpath(raw_path)
        for part in cleaned.split("/"):
            _check_name_part(part, "skill path part")
        return surface, name, cleaned

    # -- openjiuwen Tool bindings for ReActAgent ------------------------------

    def tools(self, *, repair_rounds: int = 0) -> list[LocalFunction]:
        """Return the five openjiuwen Tool instances bound to this editor (layout-switched)."""
        try:
            from openjiuwen.core.foundation.tool import ToolCard, tool
        except ImportError as exc:
            raise ImportError(
                "Wallace RSI proposer requires the optional openjiuwen extra: uv sync --extra openjiuwen"
            ) from exc
        editor = self
        surfaces = list(self.allowed_surfaces)
        limit = self.max_item_chars
        is_lite = self.layout == "liteagent"

        name_desc = (
            "The item's name; for a tool or rail, the lowercase Python module stem (without .py)."
            if is_lite
            else "The item's name; for a tool or rail, the class the file defines."
        )
        address: dict[str, Any] = {
            "surface": {"type": "string", "enum": surfaces},
            "name": {"type": "string", "description": name_desc},
        }
        if not is_lite:
            address["path"] = {
                "type": "string",
                "description": f"Skills only: the file's path in the skill's folder, such as {_SKILL_FILE}.",
            }

        reasons = {
            "target_task_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The focus tasks this change is meant to improve.",
            },
            "explanation": {
                "type": "string",
                "description": (
                    "Why you make this change, the failure it answers and the evidence it rests on (a digest or "
                    "a research report), and what it should make the agent do differently. Later proposers "
                    "learn from it why the change was made."
                ),
            },
        }
        once = (
            f"Each item is changed once{' (a repair round counts its own)' if repair_rounds else ''}, "
            f"by one {COMMIT_TOOL} or "
            f"{REMOVE_TOOL}: do it only when the change is final. The reply says what was done, or why not."
        )
        checked = (
            "The new draft changes nothing in the candidate. It is checked at once, with the static checks the "
            "candidate gets, and the reply gives its id and each check it fails. Get it right the first time: "
            "fixing a draft is for real mistakes, not for trying variants."
        )
        skill_write_note = (
            f" A skill is one {_SKILL_FILE} file with YAML frontmatter (name and description)."
            if is_lite
            else (
                f" A new skill starts with a draft of its {_SKILL_FILE}; then its files and "
                f"its {_SKILL_FILE} can be drafted and committed in any order."
            )
        )
        remove_desc = (
            f"Remove an item of the candidate harness. {once}"
            if is_lite
            else (
                "Remove an item of the candidate harness, or one file of a skill other than its "
                f"{_SKILL_FILE} (leave path empty to remove the whole skill). {once}"
            )
        )
        read_desc = (
            "Read the full current text of an item of the candidate harness, with your changes so far. "
            "Leave name empty to list a surface's items. "
            "Give draft, a draft's id, to read that draft instead. Read only text you do not have: an item "
            "your instructions cut, or a draft no longer in your context. Never read back a draft or a change "
            "you just made: you wrote its text, and the reply already said what was done."
            if is_lite
            else (
                "Read the full current text of an item of the candidate harness, with your changes so far; "
                "a skill gives all its files unless path names one. Leave name empty to list a surface's items. "
                "Give draft, a draft's id, to read that draft instead. Read only text you do not have: an item "
                "your instructions cut, or a draft no longer in your context. Never read back a draft or a change "
                "you just made: you wrote its text, and the reply already said what was done."
            )
        )

        @tool(
            card=ToolCard(
                name=WRITE_TOOL,
                description=(
                    "Write a draft of the whole text of an item of the candidate harness: a new item, or a full "
                    f"rewrite of one. For a tool or rail that is the whole Python file. The text has at most {limit} "
                    f"characters. {checked}{skill_write_note}"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        **address,
                        "text": {"type": "string", "description": "The full text."},
                        "priority": {
                            "type": "integer",
                            "description": (
                                "The prompt_section surface only, and only for a new section: its place in the agent's "
                                f"system prompt, lowest first. A new section gets {DEFAULT_SECTION_PRIORITY} if not "
                                "given."
                            ),
                        },
                    },
                    "required": ["surface", "name", "text"],
                },
                parallel_safe=False,
            )
        )
        async def write_draft(**kwargs: Any) -> str:
            return await editor.write(kwargs)

        @tool(
            card=ToolCard(
                name=EDIT_TOOL,
                description=(
                    "Make a new draft from an earlier draft by replacing one exact piece of its text. old_string must "
                    "match the earlier draft's text exactly, once, unless replace_all is set; new_string has at most "
                    f"{limit} characters. A draft made by {EDIT_TOOL} cannot be edited: no two edits in a row. To fix "
                    f"an edited draft, write the whole text with {WRITE_TOOL}, or edit the draft it was made from. "
                    f"{checked}"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "draft": {
                            "type": "string",
                            "description": f"The id of the draft to edit, such as d1; not one {EDIT_TOOL} made.",
                        },
                        "old_string": {"type": "string", "description": "The exact text of the draft to replace."},
                        "new_string": {"type": "string", "description": "The text to put in its place."},
                        "replace_all": {"type": "boolean", "description": "Replace every match of old_string."},
                    },
                    "required": ["draft", "old_string", "new_string"],
                },
                parallel_safe=False,
            )
        )
        async def edit_draft(**kwargs: Any) -> str:
            return await editor.edit(kwargs)

        @tool(
            card=ToolCard(
                name=COMMIT_TOOL,
                description=f"Commit a draft that passed its checks: write it into the candidate harness. {once}",
                input_params={
                    "type": "object",
                    "properties": {
                        "draft": {"type": "string", "description": "The draft's id, such as d1."},
                        **reasons,
                    },
                    "required": ["draft", "explanation"],
                },
                parallel_safe=False,
            )
        )
        async def commit_draft(**kwargs: Any) -> str:
            return await editor.commit(kwargs)

        @tool(
            card=ToolCard(
                name=REMOVE_TOOL,
                description=remove_desc,
                input_params={
                    "type": "object",
                    "properties": {**address, **reasons},
                    "required": ["surface", "name", "explanation"],
                },
                parallel_safe=False,
            )
        )
        async def remove_harness_item(**kwargs: Any) -> str:
            return await editor.remove(kwargs)

        @tool(
            name=READ_TOOL,
            description=read_desc,
            input_params={
                "type": "object",
                "properties": {
                    **address,
                    "name": {"type": "string", "description": "Empty to list the items."},
                    "draft": {"type": "string", "description": "A draft's id, such as d1, to read that draft."},
                },
                "required": [],
            },
        )
        async def read_harness_item(
            surface: str | None = "",
            name: str | None = "",
            path: str | None = "",
            draft: str | None = "",
        ) -> str:
            return editor.read(surface=surface or "", name=name or "", path=path or "", draft=draft or "")

        return [write_draft, edit_draft, commit_draft, remove_harness_item, read_harness_item]
