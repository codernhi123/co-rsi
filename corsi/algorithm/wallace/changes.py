# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply Wallace RSI item changes to an in-memory LiteAgent candidate package."""

from __future__ import annotations

import ast
import json
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import yaml

from .surfaces import (
    LITEAGENT_FOLDERS,
    MANIFEST_LITEAGENT,
    HarnessSurfaces,
    normalize_root,
    split_frontmatter,
)

DEFAULT_SECTION_PRIORITY = 30


@dataclass(frozen=True, slots=True)
class HarnessChange:
    """One atomic item change produced by Wallace RSI's edit tools."""

    surface: str
    operation: str
    name: str
    text: str = ""
    path: str = ""
    priority: int | None = None


def _full_path(package_root: str, rel: str) -> str:
    root = normalize_root(package_root)
    return f"{root}/{rel}" if root else rel


def _extract_liteagent_tool_names(source: str) -> list[str]:
    """Parse literal TOOLS list from a LiteAgent tool module without executing it."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "TOOLS":
                try:
                    schemas = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    return []
                if isinstance(schemas, list):
                    names = []
                    for item in schemas:
                        if isinstance(item, dict) and isinstance(item.get("name"), str):
                            names.append(item.get("name"))
                    return names
    return []


def apply_changes(
    files: Mapping[str, bytes],
    surfaces: HarnessSurfaces,
    changes: Iterable[HarnessChange],
    *,
    package_root: str = "",
    editable_predicate: Any = None,
) -> dict[str, bytes]:
    """Return a new file mapping with ``changes`` applied and agent.yaml updated."""
    updated = dict(files)
    _apply_liteagent(
        updated,
        surfaces,
        changes,
        package_root=package_root,
        editable_predicate=editable_predicate,
    )
    return updated


def _apply_liteagent(
    files: dict[str, bytes],
    surfaces: HarnessSurfaces,
    changes: Iterable[HarnessChange],
    *,
    package_root: str,
    editable_predicate: Any = None,
) -> None:
    cfg_path = _full_path(package_root, MANIFEST_LITEAGENT)
    config = yaml.safe_load(files.get(cfg_path, b"{}").decode("utf-8")) or {}
    if not isinstance(config, dict):
        config = {}
    original_config = deepcopy(config)
    for change in changes:
        if change.surface == "prompt_section":
            _liteagent_prompt(
                files,
                surfaces,
                config,
                change,
                package_root,
                editable_predicate=editable_predicate,
            )
        elif change.surface == "skill":
            _liteagent_skill(files, surfaces, config, change, package_root)
        elif change.surface == "tool":
            _liteagent_tool(files, surfaces, config, change, package_root)
        elif change.surface == "rail":
            _liteagent_rail(files, surfaces, config, change, package_root)
    if config != original_config or cfg_path not in files:
        files[cfg_path] = yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode("utf-8")


def _liteagent_prompt(
    files: dict[str, bytes],
    surfaces: HarnessSurfaces,
    config: dict[str, Any],
    change: HarnessChange,
    package_root: str,
    *,
    editable_predicate: Any = None,
) -> None:
    prompts = config.get("prompts") if isinstance(config.get("prompts"), dict) else {}
    system_rel = str(prompts.get("system") or "prompts/system.md").lstrip("./")
    system_full = _full_path(package_root, system_rel)
    manifest_full = _full_path(package_root, "prompts/sections.json")
    sys_sec_full = _full_path(package_root, "prompts/sections/system.md")

    can_direct_edit = (
        callable(editable_predicate)
        and editable_predicate(system_full)
        and not (editable_predicate(manifest_full) and editable_predicate(sys_sec_full))
    )
    is_direct_sys_mod = change.operation == "modify" and change.name == "system"
    if is_direct_sys_mod and can_direct_edit:
        files[system_full] = change.text.encode("utf-8")
        return

    if manifest_full in files:
        sections_meta = json.loads(files.get(manifest_full, b"{}").decode("utf-8"))
        if not isinstance(sections_meta, dict):
            sections_meta = {}
        if system_full in files:
            prior_ordered = sorted(
                (int(prio), name)
                for name, prio in sections_meta.items()
                if isinstance(name, str) and isinstance(prio, int) and not isinstance(prio, bool)
            )
            prior_compiled = "\n\n".join(
                files.get(_full_path(package_root, f"prompts/sections/{name}.md"), b"")
                .decode("utf-8", errors="replace")
                .strip()
                for _prio, name in prior_ordered
                if files.get(_full_path(package_root, f"prompts/sections/{name}.md"), b"").strip()
            )
            live_system = files[system_full].decode("utf-8", errors="replace").strip()
            if live_system != prior_compiled:
                for _prio, old_name in prior_ordered:
                    if old_name != "system":
                        old_full = _full_path(package_root, f"prompts/sections/{old_name}.md")
                        if editable_predicate is None or editable_predicate(old_full):
                            files.pop(old_full, None)
                if editable_predicate is None or editable_predicate(sys_sec_full):
                    sections_meta = {"system": 10}
                    files[sys_sec_full] = files[system_full]
                else:
                    override_name = "system_base" if change.name == "system_override" else "system_override"
                    override_full = _full_path(package_root, f"prompts/sections/{override_name}.md")
                    sections_meta = {override_name: 10}
                    files[override_full] = files[system_full]
    else:
        if system_full in files:
            if editable_predicate is None or editable_predicate(sys_sec_full):
                sections_meta = {"system": 10}
                files[sys_sec_full] = files[system_full]
            else:
                override_name = "system_base" if change.name == "system_override" else "system_override"
                override_full = _full_path(package_root, f"prompts/sections/{override_name}.md")
                sections_meta = {override_name: 10}
                files[override_full] = files[system_full]
        else:
            sections_meta = {"system": 10}

    if change.operation == "add":
        priority = DEFAULT_SECTION_PRIORITY if change.priority is None else change.priority
        rel = f"prompts/sections/{change.name}.md"
        files[_full_path(package_root, rel)] = change.text.encode("utf-8")
        sections_meta[change.name] = int(priority)
    elif change.operation == "modify":
        item = surfaces.section(change.name)
        rel = f"prompts/sections/{change.name}.md"
        files[_full_path(package_root, rel)] = change.text.encode("utf-8")
        if change.name not in sections_meta:
            sections_meta[change.name] = int(item.priority)
        if change.priority is not None:
            sections_meta[change.name] = int(change.priority)
    else:
        if change.name == "system":
            raise ValueError("LiteAgent requires the 'system' prompt")
        sections_meta.pop(change.name, None)
        files.pop(_full_path(package_root, f"prompts/sections/{change.name}.md"), None)

    ordered = sorted(
        (int(prio), name)
        for name, prio in sections_meta.items()
        if isinstance(name, str) and isinstance(prio, int) and not isinstance(prio, bool)
    )
    files[manifest_full] = (
        json.dumps({name: prio for prio, name in ordered}, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    rendered_parts: list[str] = []
    for _prio, name in ordered:
        sec_bytes = files.get(_full_path(package_root, f"prompts/sections/{name}.md"), b"")
        text = sec_bytes.decode("utf-8", errors="replace").strip()
        if text:
            rendered_parts.append(text)
    files[system_full] = ("\n\n".join(rendered_parts) + "\n").encode("utf-8")


def _liteagent_skill(
    files: dict[str, bytes],
    surfaces: HarnessSurfaces,
    config: dict[str, Any],
    change: HarnessChange,
    package_root: str,
) -> None:
    if change.path and change.path != "SKILL.md":
        raise ValueError(
            f"LiteAgent skills only support SKILL.md (read_skill cannot load sibling file {change.path!r})"
        )
    if change.operation == "add":
        full = _full_path(package_root, f"skills/{change.name}/SKILL.md")
        files[full] = change.text.encode("utf-8")
        return
    item = surfaces.skill(change.name)
    if change.operation == "modify":
        full = _full_path(package_root, f"{item.directory}/SKILL.md")
        files[full] = change.text.encode("utf-8")
        return
    prefix = _full_path(package_root, f"{item.directory}/")
    for path in list(files):
        if path.startswith(prefix):
            files.pop(path, None)
    selected_skills = config.get("skills")
    if isinstance(selected_skills, list) and change.name in selected_skills:
        config["skills"] = [name for name in selected_skills if name != change.name]


def _liteagent_tool(
    files: dict[str, bytes],
    surfaces: HarnessSurfaces,
    config: dict[str, Any],
    change: HarnessChange,
    package_root: str,
) -> None:
    selected = list(config.get("tools") or ())
    if change.operation == "add":
        if change.name.startswith("_") or change.name in ("files", "shell", "web"):
            raise ValueError(f"tool module name {change.name!r} is reserved")
        rel = f"tools/{change.name}.py"
        full = _full_path(package_root, rel)
        if full in files:
            raise ValueError(f"tool file {rel} already exists")
        files[full] = change.text.encode("utf-8")
        for tool_name in _extract_liteagent_tool_names(change.text):
            if tool_name not in selected:
                selected.append(tool_name)
        config["tools"] = selected
        return
    item = surfaces.code_item("tool", change.name)
    full = _full_path(package_root, item.file)
    old_names = set(_extract_liteagent_tool_names(item.text))
    if change.operation == "modify":
        files[full] = change.text.encode("utf-8")
        new_names = _extract_liteagent_tool_names(change.text)
        kept = [name for name in selected if name not in old_names]
        for name in new_names:
            if name not in kept:
                kept.append(name)
        config["tools"] = kept
        return
    config["tools"] = [name for name in selected if name not in old_names]
    files.pop(full, None)


def _liteagent_rail(
    files: dict[str, bytes],
    surfaces: HarnessSurfaces,
    config: dict[str, Any],
    change: HarnessChange,
    package_root: str,
) -> None:
    selected = list(config.get("rails") or ())
    if change.operation == "add":
        if change.name.startswith("_") or change.name in ("skills", "subagents", "jev_gate"):
            raise ValueError(f"rail module name {change.name!r} is reserved")
        rel = f"rails/{change.name}.py"
        full = _full_path(package_root, rel)
        if full in files:
            raise ValueError(f"rail file {rel} already exists")
        files[full] = change.text.encode("utf-8")
        if change.name not in selected:
            selected.append(change.name)
        config["rails"] = selected
        return
    item = surfaces.code_item("rail", change.name)
    full = _full_path(package_root, item.file)
    if change.operation == "modify":
        files[full] = change.text.encode("utf-8")
        return
    config["rails"] = [name for name in selected if name != change.name]
    files.pop(full, None)


def validate_skill_md(name: str, text: str) -> str:
    """Return error string if SKILL.md frontmatter or body is invalid, else empty string."""
    frontmatter, body = split_frontmatter(text)
    if not frontmatter:
        return f"skills/{name}/SKILL.md requires YAML frontmatter with name and description"
    raw_name = frontmatter.get("name")
    if not isinstance(raw_name, str) or raw_name != name:
        return f"skills/{name}/SKILL.md frontmatter name must be string {name!r}"
    raw_desc = frontmatter.get("description")
    if not isinstance(raw_desc, str) or not raw_desc.strip() or "\n" in raw_desc.strip():
        return f"skills/{name}/SKILL.md requires a non-empty one-line string description"
    if not body.strip():
        return f"skills/{name}/SKILL.md requires instructions after frontmatter"
    return ""


def virtual_path_for(change: HarnessChange, layout: str = "liteagent") -> str:
    _ = layout
    folders = LITEAGENT_FOLDERS
    if change.surface == "prompt_section":
        return f"{folders.get('prompt_section')}/{change.name}.md"
    if change.surface == "skill":
        target = change.path or "SKILL.md"
        return f"skills/{change.name}/{target}"
    return f"{folders.get(change.surface)}/{change.name}.py"


def normalize_skill_relpath(path: str) -> str:
    cleaned = PurePosixPath(path.strip().lstrip("/")).as_posix()
    return "" if cleaned in ("", ".") else cleaned
