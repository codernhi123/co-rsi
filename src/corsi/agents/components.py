# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted component declarations, resolved before candidate code is executed."""

import re
from itertools import combinations
from pathlib import Path

import yaml

from corsi.contracts.models import ScopeSpec, validate_relative_path
from corsi.substrate.storage.scope_guard import ScopeGuard

DEFAULT_FILE = Path(__file__).parent / "liteagent/resources.yaml"
CATEGORIES = frozenset({"prompt", "skill", "tool", "plugin", "code", "config"})


class Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key, value in node.value:
        key = loader.construct_object(key, deep=True)
        if not isinstance(key, str) or key in result:
            raise ValueError("Resource YAML keys must be unique strings")
        result[key] = loader.construct_object(value, deep=True)
    return result


Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(content):
    loader = Loader(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def rules(value=None):
    value = read_yaml(DEFAULT_FILE.read_bytes())["liteagent"] if value is None else value
    if not isinstance(value, dict) or not value:
        raise ValueError("components must be a nonempty mapping")
    result = {}
    for name, paths in value.items():
        invalid_component = "Components require distinct names and nonempty path lists"
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(invalid_component)
        if name not in CATEGORIES:
            allowed = ", ".join(sorted(CATEGORIES))
            raise ValueError(f"Unknown component category {name!r}; expected one of: {allowed}")
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
            raise ValueError(invalid_component)
        if len(paths) != len(set(paths)):
            raise ValueError(invalid_component)
        for path in paths:
            validate_relative_path(path)
            if "*" in path and path not in ("skills/*/SKILL.md", "codex-rs/core/src/session/**/*.rs"):
                if not path.endswith("/**") or "*" in path[:-3]:
                    raise ValueError(f"Unsupported resource path: {path}")
            if path == "components.yaml":
                raise ValueError("The frozen component declaration is not editable: " + path)
        ScopeGuard(ScopeSpec(paths))
        result[name] = list(paths)
    # Ambiguous file ownership would make permissions and transfer misleading.
    for paths, other in combinations(result.values(), 2):
        for left in paths:
            for right in other:
                if _overlap(left, right):
                    raise ValueError(f"Component paths overlap: {left} and {right}")
    return result


def _covers(upper, lower):
    if "*" not in lower:
        return ScopeGuard(ScopeSpec([upper])).resolve(lower) == "editable"
    return upper == lower or (upper.endswith("/**") and lower.startswith(upper[:-2]))


def _overlap(left, right):
    if _covers(left, right) or _covers(right, left):
        return True
    for glob, directory in ((left, right), (right, left)):
        parts = directory.split("/")
        if glob == "skills/*/SKILL.md" and len(parts) == 3:
            if parts[0] == "skills" and parts[-1] == "**":
                return True
    return False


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


def snapshot_rules(files):
    """Transfers and reports use the declaration frozen in the run's root."""
    return rules(read_yaml(files["components.yaml"].content))


def freeze_declaration(source, declaration):
    path = Path(source) / "components.yaml"
    if not path.is_file() or read_yaml(path.read_bytes()) != declaration:
        path.write_text(yaml.safe_dump(declaration, sort_keys=True), encoding="utf-8")


def component_for(path, declarations=None):
    for name, paths in rules(declarations).items():
        if ScopeGuard(ScopeSpec(paths)).resolve(path) == "editable":
            return name
    return None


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
    supported = rules(declarations)
    error = label + " must contain distinct declared resources: " + ", ".join(supported)
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in supported for item in value):
        raise ValueError(error)
    if len(set(value)) != len(value) or (not value and not allow_empty):
        raise ValueError(error)
    return value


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
