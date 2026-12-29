# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI harness surfaces for Co-RSI's built-in LiteAgent packages.

Targets Co-RSI's built-in ``LiteAgent`` (``agent.yaml``, modular ``prompts/sections/`` compiled
into ``prompts/system.md``, ``SKILL.md``-only skills, module-level ``TOOLS`` + handler functions,
and ``class Rail(AgentRail)``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, NamedTuple

import yaml

MANIFEST_LITEAGENT = "agent.yaml"
SURFACE_NAMES = ("prompt_section", "skill", "tool", "rail")
CODE_SURFACES = ("tool", "rail")
LAYOUTS = ("auto", "liteagent")

LITEAGENT_FOLDERS = {
    "prompt_section": "prompts",
    "skill": "skills",
    "tool": "tools",
    "rail": "rails",
}


class SurfaceError(ValueError):
    """Raised when a candidate package cannot be parsed into Wallace RSI's four surfaces."""


@dataclass(frozen=True, slots=True)
class PromptSectionItem:
    name: str
    text: str
    file: str
    priority: int = 100


@dataclass(frozen=True, slots=True)
class SkillItem:
    name: str
    description: str
    body: str
    directory: str
    files: dict[str, str] = field(default_factory=dict)
    other_files: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CodeItem:
    name: str
    text: str
    file: str


@dataclass(frozen=True, slots=True)
class HarnessSurfaces:
    """Flat Wallace RSI item view over a LiteAgent candidate package."""

    layout: str = "liteagent"
    prompt_sections: tuple[PromptSectionItem, ...] = ()
    skills: tuple[SkillItem, ...] = ()
    tools: tuple[CodeItem, ...] = ()
    rails: tuple[CodeItem, ...] = ()

    def items(self, surface: str) -> tuple[Any, ...]:
        mapping = {
            "prompt_section": self.prompt_sections,
            "skill": self.skills,
            "tool": self.tools,
            "rail": self.rails,
        }
        if surface not in mapping:
            raise KeyError(f"unknown surface {surface!r}")
        return mapping.get(surface, ())

    def names(self, surface: str) -> tuple[str, ...]:
        return tuple(item.name for item in self.items(surface))

    def section(self, name: str) -> PromptSectionItem:
        for item in self.prompt_sections:
            if item.name == name:
                return item
        raise KeyError(f"no prompt section named {name!r}")

    def skill(self, name: str) -> SkillItem:
        for item in self.skills:
            if item.name == name:
                return item
        raise KeyError(f"no skill named {name!r}")

    def code_item(self, surface: str, name: str) -> CodeItem:
        for item in self.items(surface):
            if item.name == name:
                return item
        raise KeyError(f"no {surface} named {name!r}")


class HarnessFile(NamedTuple):
    """Virtual path, package-relative real path, UTF-8 text, and optional section priority."""

    path: str
    real: str
    text: str
    priority: int | None = None


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split optional YAML frontmatter from Markdown body."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}, text
    header_text = "".join(lines[1:end])
    try:
        parsed = yaml.safe_load(header_text)
    except yaml.YAMLError:
        return {}, text
    meta = parsed if isinstance(parsed, dict) else {}
    start_body = end + 1
    body = "".join(lines[start_body:]).lstrip("\r\n")
    return meta, body


def normalize_root(package_root: str) -> str:
    cleaned = package_root.strip().strip("/")
    return "" if cleaned in ("", ".") else cleaned


def package_files(files: Mapping[str, bytes], *, package_root: str = "") -> dict[str, bytes]:
    """Slice ``files`` to those inside ``package_root`` with package-relative POSIX keys."""
    root = normalize_root(package_root)
    if not root:
        return dict(files)
    prefix = f"{root}/"
    prefix_len = len(prefix)
    result: dict[str, bytes] = {}
    for path, content in files.items():
        if path.startswith(prefix):
            result[path[prefix_len:]] = content
    return result


def detect_layout(files: Mapping[str, bytes], *, package_root: str = "", layout: str = "auto") -> str:
    """Validate that the harness package uses the supported ``liteagent`` layout."""
    if layout not in LAYOUTS:
        raise SurfaceError(f"Unknown surface layout {layout!r}; expected one of {', '.join(LAYOUTS)}")
    scoped = package_files(files, package_root=package_root)
    if layout == "liteagent":
        return "liteagent"
    if MANIFEST_LITEAGENT in scoped:
        return "liteagent"
    raise SurfaceError("Candidate package does not contain agent.yaml (liteagent)")


def folders_for(layout: str = "liteagent") -> dict[str, str]:
    _ = layout
    return LITEAGENT_FOLDERS


def read_surfaces(
    files: Mapping[str, bytes],
    *,
    package_root: str = "",
    layout: str = "auto",
) -> HarnessSurfaces:
    """Read a candidate package's four surfaces from an in-memory file mapping."""
    detect_layout(files, package_root=package_root, layout=layout)
    scoped = package_files(files, package_root=package_root)
    return _read_liteagent_surfaces(scoped)


def harness_files(surfaces: HarnessSurfaces) -> list[HarnessFile]:
    """Return every text file of the harness under its virtual path, sorted."""
    folders = folders_for(surfaces.layout)
    items: list[HarnessFile] = []
    for section in surfaces.prompt_sections:
        vpath = f"{folders.get('prompt_section')}/{section.name}.md"
        items.append(HarnessFile(vpath, section.file, section.text, section.priority))
    for skill in surfaces.skills:
        for rel, text in skill.files.items():
            items.append(HarnessFile(f"skills/{skill.name}/{rel}", f"{skill.directory}/{rel}", text))
    for surface in CODE_SURFACES:
        folder = folders.get(surface)
        for code in surfaces.items(surface):
            items.append(HarnessFile(f"{folder}/{code.name}.py", code.file, code.text))
    items.sort()
    return items


def _decode_utf8(raw: bytes, path: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SurfaceError(f"{path} is not valid UTF-8") from exc


def _read_skills_from_dirs(
    files: Mapping[str, bytes],
    skill_dirs: list[str],
    problems: list[str],
) -> tuple[SkillItem, ...]:
    items: list[SkillItem] = []
    seen: set[str] = set()
    for directory in skill_dirs:
        parts = PurePosixPath(directory).parts
        if len(parts) != 2 or parts[0] != "skills":
            problems.append(f"skill {directory!r} is not in skills/")
            continue
        name = parts[1]
        if name in seen:
            problems.append(f"two skills are named {name!r}")
            continue
        seen.add(name)
        prefix = f"{directory}/"
        prefix_len = len(prefix)
        text_files: dict[str, str] = {}
        other_files: dict[str, int] = {}
        for path in sorted(files):
            if not path.startswith(prefix):
                continue
            rel = path[prefix_len:]
            raw = files.get(path, b"")
            try:
                text_files[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                other_files[rel] = len(raw)
        if not text_files and not other_files:
            problems.append(f"skill directory {directory!r} has no files")
            continue
        frontmatter, body = split_frontmatter(text_files.get("SKILL.md", ""))
        desc = " ".join(str(frontmatter.get("description") or "").split())
        items.append(
            SkillItem(
                name=name,
                description=desc,
                body=body,
                directory=directory,
                files=text_files,
                other_files=other_files,
            )
        )
    return tuple(items)


def _read_liteagent_surfaces(files: Mapping[str, bytes]) -> HarnessSurfaces:
    raw_cfg = files.get(MANIFEST_LITEAGENT)
    if raw_cfg is None:
        raise SurfaceError(f"the package has no {MANIFEST_LITEAGENT}")
    try:
        config = yaml.safe_load(_decode_utf8(raw_cfg, MANIFEST_LITEAGENT))
    except yaml.YAMLError as exc:
        raise SurfaceError(f"invalid {MANIFEST_LITEAGENT}: {exc}") from exc
    if not isinstance(config, dict):
        raise SurfaceError(f"{MANIFEST_LITEAGENT} must be a YAML mapping")

    problems: list[str] = []
    # Prompts: modular prompts/sections.json (+ prompts/sections/<name>.md) when present,
    # otherwise fall back to the single LiteAgent prompts/system.md file.
    prompts_cfg = config.get("prompts") if isinstance(config.get("prompts"), dict) else {}
    system_rel = str(prompts_cfg.get("system") or "prompts/system.md").lstrip("./")
    sections: list[PromptSectionItem] = []
    raw_sections_manifest = files.get("prompts/sections.json")
    if raw_sections_manifest is not None:
        try:
            sections_meta = json.loads(_decode_utf8(raw_sections_manifest, "prompts/sections.json"))
        except json.JSONDecodeError as exc:
            problems.append(f"invalid prompts/sections.json: {exc}")
            sections_meta = {}
        if not isinstance(sections_meta, dict):
            problems.append("prompts/sections.json must be a JSON object")
            sections_meta = {}
        ordered_entries = sorted(
            (
                (int(priority), str(name))
                for name, priority in sections_meta.items()
                if isinstance(name, str) and isinstance(priority, int) and not isinstance(priority, bool)
            )
        )
        for priority, name in ordered_entries:
            rel = f"prompts/sections/{name}.md"
            raw = files.get(rel)
            if raw is None:
                problems.append(f"prompt section file {rel!r} is missing")
                continue
            sections.append(PromptSectionItem(name=name, text=_decode_utf8(raw, rel), file=rel, priority=priority))
        if system_rel in files:
            system_text = _decode_utf8(files[system_rel], system_rel)
            compiled = "\n\n".join(item.text.strip() for item in sections if item.text.strip())
            if system_text.strip() != compiled:
                sections = [PromptSectionItem(name="system", text=system_text, file=system_rel, priority=10)]
    else:
        raw = files.get(system_rel)
        if raw is None:
            problems.append(f"prompt file {system_rel!r} is missing")
        else:
            sections.append(
                PromptSectionItem(name="system", text=_decode_utf8(raw, system_rel), file=system_rel, priority=10)
            )

    # Skills: auto-discovered under skills/<name>/
    skill_dir_set: set[str] = set()
    for path in files:
        parts = PurePosixPath(path).parts
        if len(parts) >= 3 and parts[0] == "skills":
            skill_dir_set.add(f"skills/{parts[1]}")
    skills = _read_skills_from_dirs(files, sorted(skill_dir_set), problems)

    # Tools: custom tool modules under tools/*.py (excluding LiteAgent's built-in runtime modules)
    builtin_tool_modules = {"files", "shell", "web"}
    tools: list[CodeItem] = []
    for path in sorted(files):
        parts = PurePosixPath(path).parts
        if len(parts) != 2 or parts[0] != "tools" or not path.endswith(".py"):
            continue
        mod_name = PurePosixPath(path).stem
        if mod_name in builtin_tool_modules or mod_name == "__init__":
            continue
        text = _decode_utf8(files.get(path, b""), path)
        tools.append(CodeItem(name=mod_name, text=text, file=path))

    # Rails: selected custom rails under rails/<name>.py (excluding built-in skills/subagents/jev_gate)
    reserved_rails = {"skills", "subagents", "jev_gate"}
    selected_rails = config.get("rails") if isinstance(config.get("rails"), list) else []
    rail_names = sorted({str(name) for name in selected_rails if isinstance(name, str) and name not in reserved_rails})
    rails: list[CodeItem] = []
    for name in rail_names:
        rel = f"rails/{name}.py"
        raw = files.get(rel)
        if raw is None:
            problems.append(f"selected rail file {rel!r} is missing")
            continue
        rails.append(CodeItem(name=name, text=_decode_utf8(raw, rel), file=rel))

    if problems:
        raise SurfaceError("the package cannot be read as LiteAgent items: " + "; ".join(problems))
    return HarnessSurfaces(
        layout="liteagent",
        prompt_sections=tuple(sections),
        skills=skills,
        tools=tuple(tools),
        rails=tuple(rails),
    )


def normalize_diff_files(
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
        sec_prefix = f"{prefix}prompts/sections/"
        sections_changed = (before.get(sec_json) != after.get(sec_json)) or any(
            before.get(path) != after.get(path)
            for path in (*before, *after)
            if path.startswith(sec_prefix)
        )
        if not sections_changed and before.get(sys_md) != after.get(sys_md):
            continue
        if sec_json not in before and sec_sys not in before and sys_md in before:
            before[sec_sys] = before[sys_md]
        if sec_json not in after and sec_sys not in after and sys_md in after:
            after[sec_sys] = after[sys_md]
        before.pop(sec_json, None)
        after.pop(sec_json, None)
        before.pop(sys_md, None)
        after.pop(sys_md, None)
    return before, after
