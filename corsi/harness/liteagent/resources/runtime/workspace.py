# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve and load the resources of the selected candidate."""

import ast
import re
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from importlib.util import module_from_spec, spec_from_file_location
from inspect import iscoroutinefunction
from pathlib import Path, PurePosixPath, PureWindowsPath

from corsi.harness.components import read_yaml, validate_agent
from corsi.harness.components import skill_description as skill_description

RESERVED_RAILS = frozenset({"skills", "subagents"})
FILE_TOOL_NAMES = frozenset({"list_files", "read_file", "write_file", "delete_file"})
RESERVED_TOOL_NAMES = FILE_TOOL_NAMES | {"read_skill", "delegate"}


@dataclass(frozen=True)
class Tool:
    schema: dict
    call: object
    delegable: bool = True


@dataclass
class WorkspaceBundle:
    root: Path
    system_prompt: str
    tools: dict[str, Tool] = field(default_factory=dict)
    rails: list = field(default_factory=list)

    def register_tool(self, schema, call, *, delegable=True, extension=False):
        name = schema["name"]
        if extension and name in RESERVED_TOOL_NAMES:
            raise ValueError(f"Reserved LiteAgent tool: {name}")
        if name in self.tools:
            raise ValueError(f"Duplicate LiteAgent tool: {name}")
        if not iscoroutinefunction(call):
            raise ValueError(f"LiteAgent tool {name} requires an async implementation")
        self.tools[name] = Tool(deepcopy(schema), call, delegable)


def resource_path(root, value):
    root = Path(root).resolve(strict=True)
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("Expected a relative candidate path")
    parts = PurePosixPath(value.replace("\\", "/"))
    qualified = PureWindowsPath(value).drive or ":" in value
    if not parts.parts or parts.is_absolute() or qualified:
        raise ValueError(f"Invalid candidate resource path: {value}")
    path = root
    for part in parts.parts:
        if part == ".." or (sys.platform == "win32" and part != part.rstrip(" .")):
            raise ValueError(f"Invalid candidate resource path: {value}")
        path = path / part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"Candidate resource links are unsupported: {value}")
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Candidate resource escapes its root: {value}")
    return path


@dataclass(frozen=True)
class Role:
    description: str
    tools: tuple[str, ...]
    max_turns: int
    prompt: str


def parse_role(text, name):
    path = f"sub_agents/{name}.md"
    lines = text.splitlines(keepends=True)
    end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
    if not end or lines[0].strip() != "---":
        raise ValueError(f"{path} requires YAML frontmatter")
    metadata = read_yaml("".join(lines[1:end]))
    prompt = "".join(lines[end + 1:]).strip()
    invalid = f"{path} requires matching name, description, tools, positive max_turns and a prompt"
    if not isinstance(metadata, dict) or set(metadata) != {"name", "description", "tools", "max_turns"}:
        raise ValueError(invalid)
    description, tools, turns = metadata["description"], metadata["tools"], metadata["max_turns"]
    if metadata["name"] != name or not isinstance(description, str) or not description.strip():
        raise ValueError(invalid)
    if not isinstance(tools, list) or any(
        not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", tool) for tool in tools
    ):
        raise ValueError(invalid)
    if len(set(tools)) != len(tools) or type(turns) is not int or turns <= 0:
        raise ValueError(invalid)
    if not prompt:
        raise ValueError(invalid)
    return Role(metadata["description"], tuple(metadata["tools"]), metadata["max_turns"], prompt)


def _tool_schemas(source, path):
    """Read the module's literal declarations without executing candidate code."""
    try:
        tree = ast.parse(source)
        declarations = []
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "TOOLS":
                    declarations.append(node.value)
                    break
        (schemas,) = [ast.literal_eval(node) for node in declarations]
    except (SyntaxError, ValueError, TypeError) as exc:
        raise ValueError(f"{path} must declare one literal TOOLS list") from exc
    if not isinstance(schemas, list) or not schemas:
        raise ValueError(f"{path} must declare a non-empty TOOLS list")
    for schema in schemas:
        invalid = f"Invalid tool schema in {path}"
        if not isinstance(schema, dict):
            raise ValueError(invalid)
        name = schema.get("name")
        description = schema.get("description")
        parameters = schema.get("parameters")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(invalid)
        if not isinstance(description, str) or not description.strip():
            raise ValueError(invalid)
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError(invalid)
    return schemas


def selected_tools(read, paths, names, *, complete=True):
    definitions = {}
    for path in sorted(paths):
        parts = PurePosixPath(path).parts
        if len(parts) != 2 or parts[0] != "tools" or not path.endswith(".py"):
            continue
        for schema in _tool_schemas(read(path), path):
            name = schema["name"]
            if path == "tools/files.py" and name not in FILE_TOOL_NAMES:
                raise ValueError(f"{path} is reserved for task file tools")
            if name in RESERVED_TOOL_NAMES and not (path == "tools/files.py" and name in FILE_TOOL_NAMES):
                raise ValueError(f"Reserved LiteAgent tool: {name}")
            if name in definitions:
                raise ValueError(f"Duplicate LiteAgent tool: {name}")
            definitions[name] = path, schema
    if RESERVED_TOOL_NAMES.intersection(names):
        raise ValueError("Agent configuration cannot select host file or Rail tools")
    for name in names:
        if complete and name not in definitions:
            raise ValueError(f"Candidate missing selected LiteAgent tool: {name}")
    return [definitions[name] for name in names if name in definitions]


def _load_module(name, path):
    spec = spec_from_file_location(f"_liteagent_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load candidate plugin {path}")
    loaded = module_from_spec(spec)
    sys.modules[spec.name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def _is_valid_rail_class(candidate, local_base):
    if not isinstance(candidate, type) or candidate is local_base:
        return False
    if issubclass(candidate, local_base):
        return True
    for mod_name in (
        "runtime.rail_base",
        "corsi.harness.liteagent.resources.runtime.rail_base",
        "openjiuwen.core.single_agent.rail.base",
    ):
        alt_mod = sys.modules.get(mod_name)
        alt_base = getattr(alt_mod, "AgentRail", None) if alt_mod is not None else None
        if alt_base is not None and candidate is not alt_base and issubclass(candidate, alt_base):
            return True
    return False


def _load_rail_base():
    if __package__:
        from .rail_base import AgentRail

        return AgentRail
    try:
        from runtime.rail_base import AgentRail
    except ImportError:
        from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail
    return AgentRail


def load(workspace_dir):
    AgentRail = _load_rail_base()

    root = Path(workspace_dir)
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise ValueError("Candidate directory links are unsupported")
    root = root.resolve(strict=True)
    config = validate_agent(resource_path(root, "agent.yaml").read_bytes())
    prompt = config.get("prompts", {}).get("system", "prompts/system.md")
    bundle = WorkspaceBundle(root, resource_path(root, prompt).read_text(encoding="utf-8"))
    tool_dir = resource_path(root, "tools")
    paths = [path.relative_to(root).as_posix() for path in tool_dir.glob("*.py")]
    selected = selected_tools(
        lambda path: resource_path(root, path).read_bytes(),
        paths,
        config.get("tools", []),
    )
    modules = {}
    for path, schema in selected:
        if path not in modules:
            modules[path] = _load_module("tool_" + Path(path).stem, resource_path(root, path))
        name = schema["name"]
        method = getattr(modules[path], name, None)
        bundle.register_tool(schema, method)

    rails = config.get("rails", [])
    if RESERVED_RAILS.intersection(rails):
        raise ValueError("Agent configuration cannot explicitly select built-in Rails")
    for name in ("skills", "subagents", *rails):
        plugin = _load_module(f"rail_{name}", resource_path(root, f"rails/{name}.py"))
        rail = getattr(plugin, "Rail", None)
        if not _is_valid_rail_class(rail, AgentRail):
            raise ValueError(f"rails/{name}.py must export a Rail class inheriting AgentRail")
        if name in RESERVED_RAILS:
            bundle.rails.append(rail(root, config))
        else:
            bundle.rails.append(rail())
    return bundle
