# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted component declarations, resolved before candidate code is executed."""

import re
from pathlib import Path

import yaml

from corsi.contracts.models import validate_relative_path
from corsi.substrate.storage.component_rules import (
    CATEGORIES as CATEGORIES,
)
from corsi.substrate.storage.component_rules import (
    Loader as Loader,
)
from corsi.substrate.storage.component_rules import (
    _covers as _covers,
)
from corsi.substrate.storage.component_rules import (
    _overlap as _overlap,
)
from corsi.substrate.storage.component_rules import (
    component_for as _component_for,
)
from corsi.substrate.storage.component_rules import (
    component_names as _component_names,
)
from corsi.substrate.storage.component_rules import (
    read_yaml as read_yaml,
)
from corsi.substrate.storage.component_rules import (
    rules as _strict_rules,
)
from corsi.substrate.storage.component_rules import (
    snapshot_rules as snapshot_rules,
)

DEFAULT_FILE = Path(__file__).parent / "liteagent/resources.yaml"


def rules(value=None):
    value = read_yaml(DEFAULT_FILE.read_bytes())["liteagent"] if value is None else value
    return _strict_rules(value)


def resource_files(source):
    """List regular files from a bundled seed using the staging exclusions."""
    source = Path(source)
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if "__pycache__" in relative.parts or path.suffix in (".pyc", ".pyo"):
            continue
        if not path.is_symlink() and path.is_file():
            yield relative.as_posix()


def skill_description(stream, name):
    """Validate a SKILL.md YAML frontmatter header and return its description."""
    header = []
    if stream.readline().strip() == "---":
        for line in stream:
            if line.strip() == "---":
                metadata = yaml.safe_load("".join(header))
                if isinstance(metadata, dict) and metadata.get("name") == name:
                    description = metadata.get("description")
                    if isinstance(description, str) and description.strip():
                        return description
                break
            header.append(line)
    raise ValueError(f"skills/{name}/SKILL.md requires matching name and a description")


def read_component_file(path):
    """Read the same bounded declaration for experiment loading and inspection."""
    with Path(path).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Component declaration exceeds size limit")
    try:
        value = read_yaml(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid resource declaration YAML: {Path(path).name}") from exc
    return rules(value), raw


def backend_rules(selected, explicit=None):
    """The registered manifest is the upper bound for each experiment category."""
    manifest = Path(__file__).parent / selected.resource_manifest
    declaration = read_yaml(manifest.read_bytes())
    if selected.resource_key is not None:
        declaration = declaration[selected.resource_key]
    upper = rules(declaration)
    if selected.resource_categories:
        upper = {name: upper[name] for name in selected.resource_categories}
    if explicit is None:
        return upper
    declared = rules(explicit)
    for name, paths in declared.items():
        allowed_paths = upper.get(name, ())
        for path in paths:
            if not any(_covers(allowed, path) for allowed in allowed_paths):
                raise ValueError(
                    f"Resource {name}: {path} is outside the registered Harness declaration for this category"
                )
    return declared


def freeze_declaration(source, declaration):
    path = Path(source) / "components.yaml"
    if not path.is_file() or read_yaml(path.read_bytes()) != declaration:
        path.write_text(yaml.safe_dump(declaration, sort_keys=True), encoding="utf-8")


def component_for(path, declarations=None):
    return _component_for(path, rules(declarations))


def validate_agent(content):
    """Only resource selections belong in candidate Agent configuration."""
    config = read_yaml(content)
    if not isinstance(config, dict) or set(config) - {
        "prompts",
        "tools",
        "skills",
        "rails",
        "sub_agents",
    }:
        raise ValueError("agent.yaml permits resource selections only; model and execution controls are trusted")
    prompts = config.get("prompts", {})
    if not isinstance(prompts, dict) or set(prompts) - {"system"}:
        raise ValueError("Invalid Agent prompt selections")
    for path in prompts.values():
        validate_relative_path(path)
        if not path.startswith("prompts/") or "*" in path:
            raise ValueError("Agent prompts must select files under prompts/")
    for key in ("tools", "skills", "rails", "sub_agents"):
        names = config.get(key, [])
        if (
            not isinstance(names, list)
            or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in names)
            or len(names) != len(set(names))
        ):
            raise ValueError("Agent resource selections must be distinct simple names")
    return config


def component_names(value, label, *, allow_empty=False, declarations=None):
    return _component_names(value, label, allow_empty=allow_empty, declarations=rules(declarations))


def _validate_scope_entry_list(value, label, declared, *, allow_empty=False, allow_subtrees=False):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"{label} must contain distinct declared categories or resource paths")
    if len(set(value)) != len(value) or (not value and not allow_empty):
        raise ValueError(f"{label} must contain distinct declared categories or resource paths")
    all_declared = [path for paths in declared.values() for path in paths]
    for item in value:
        if item in declared:
            continue
        validate_relative_path(item)
        if "*" in item:
            valid_subtree = allow_subtrees and (
                item == "skills/*/SKILL.md" or (item.endswith("/**") and item.count("*") == 2)
            )
            if not valid_subtree:
                raise ValueError(f"Unsupported scope pattern in {label}: {item}")
        if not any(_covers(bound, item) for bound in all_declared):
            raise ValueError(f"{label} entry {item!r} is outside declared components")
    return list(value)


def evolution_categories(entries, declarations=None):
    """Resolve category names and paths/patterns to unique declared category names."""
    declared = rules(declarations)
    categories = []
    for item in entries:
        if item in declared:
            if item not in categories:
                categories.append(item)
            continue
        if "*" not in item:
            cat = component_for(item, declared)
            if cat is not None and cat not in categories:
                categories.append(cat)
            continue
        for cat, bounds in declared.items():
            if any(_covers(bound, item) or _covers(item, bound) for bound in bounds):
                if cat not in categories:
                    categories.append(cat)
    return categories


def validate_evolution_resources(policy, declarations=None, *, allow_subtrees=False):
    """Check selected categories/paths and module paths against the declared resource limit."""
    declared = rules(declarations)
    if not isinstance(policy, dict):
        raise ValueError("scope must be a mapping")
    editable = _validate_scope_entry_list(
        policy.get("editable"),
        "editable",
        declared,
        allow_subtrees=allow_subtrees,
    )
    readonly = _validate_scope_entry_list(
        policy.get("readonly", []),
        "readonly",
        declared,
        allow_empty=True,
        allow_subtrees=allow_subtrees,
    )
    if set(editable) & set(readonly):
        raise ValueError("Editable and readonly resources must be disjoint")
    if "modules" not in policy:
        return editable, readonly
    modules = policy["modules"]
    if not isinstance(modules, dict):
        raise ValueError("scope.modules must map module names to exact file lists")
    allowed = [path for item in editable for path in (declared[item] if item in declared else [item])]
    for name, paths in modules.items():
        valid_name = isinstance(name, str) and bool(name.strip())
        if not valid_name or not isinstance(paths, list) or not paths:
            raise ValueError("Evolution modules require names and nonempty file lists")
        for path in paths:
            validate_relative_path(path)
            valid_subtree = allow_subtrees and (
                path == "skills/*/SKILL.md" or (path.endswith("/**") and path.count("*") == 2)
            )
            if ("*" in path and not valid_subtree) or not any(_covers(bound, path) for bound in allowed):
                raise ValueError("Evolution module file is outside editable components")
    return editable, readonly
