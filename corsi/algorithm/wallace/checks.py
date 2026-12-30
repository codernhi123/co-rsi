# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static safety, parse, schema, and rail-contract checks for Wallace RSI LiteAgent candidates."""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .changes import validate_skill_md
from .surfaces import (
    CODE_SURFACES,
    HarnessSurfaces,
    SurfaceError,
    package_files,
    read_surfaces,
)

_UNSAFE_IMPORTS = frozenset(
    {
        "_imp",
        "_io",
        "_operator",
        "_os",
        "_posixsubprocess",
        "_subprocess",
        "_thread",
        "aiohttp",
        "asyncio.subprocess",
        "bdb",
        "builtins",
        "bz2",
        "cProfile",
        "cffi",
        "cloudpickle",
        "code",
        "codecs",
        "codeop",
        "compileall",
        "concurrent",
        "corsi",
        "ctypes",
        "curses",
        "dbm",
        "dill",
        "doctest",
        "ensurepip",
        "faulthandler",
        "fcntl",
        "fileinput",
        "fnmatch",
        "ftplib",
        "gc",
        "getpass",
        "glob",
        "grp",
        "gzip",
        "http",
        "httpx",
        "imaplib",
        "importlib",
        "inspect",
        "io",
        "linecache",
        "lzma",
        "marshal",
        "middleware",
        "mmap",
        "multiprocessing",
        "nt",
        "operator",
        "os",
        "pathlib",
        "pdb",
        "pickle",
        "pip",
        "pkgutil",
        "platform",
        "poplib",
        "posix",
        "profile",
        "pty",
        "pwd",
        "py_compile",
        "pydoc",
        "rails",
        "readline",
        "requests",
        "resource",
        "rlcompleter",
        "runpy",
        "runtime",
        "shelve",
        "shutil",
        "signal",
        "site",
        "smtplib",
        "socket",
        "socketserver",
        "sqlite3",
        "ssl",
        "sub_agents",
        "subprocess",
        "sys",
        "sysconfig",
        "tarfile",
        "telnetlib",
        "tempfile",
        "termios",
        "threading",
        "timeit",
        "tools",
        "trace",
        "urllib",
        "urllib3",
        "venv",
        "webbrowser",
        "xmlrpc",
        "zipfile",
        "zipimport",
    }
)
_UNSAFE_CALLS = frozenset(
    {
        "Popen",
        "__import__",
        "breakpoint",
        "check_call",
        "check_output",
        "compile",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "delattr",
        "eval",
        "exec",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)
_UNSAFE_NAME_REFS = _UNSAFE_CALLS | frozenset({"__builtins__", "getattr"})
_UNSAFE_ATTR_CALLS = frozenset(
    {
        "CDLL",
        "OleDLL",
        "Popen",
        "PyDLL",
        "WinDLL",
        "check_call",
        "check_output",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "exec_module",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "fork",
        "forkpty",
        "import_module",
        "kill",
        "killpg",
        "load_module",
        "open",
        "popen",
        "spawn",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "system",
    }
)
_UNSAFE_DUNDER_ATTRS = frozenset(
    {
        "__base__",
        "__bases__",
        "__builtins__",
        "__class__",
        "__closure__",
        "__code__",
        "__dict__",
        "__getattribute__",
        "__globals__",
        "__import__",
        "__loader__",
        "__mro__",
        "__reduce__",
        "__reduce_ex__",
        "__spec__",
        "__subclasses__",
    }
)
_SKILL_FORBIDDEN_SUFFIXES = frozenset(
    {
        ".bash",
        ".bat",
        ".cmd",
        ".com",
        ".csh",
        ".dll",
        ".dylib",
        ".exe",
        ".ksh",
        ".msi",
        ".pl",
        ".ps1",
        ".rb",
        ".sh",
        ".so",
        ".vbs",
        ".zsh",
    }
)
_EXECUTABLE_MAGICS = (
    b"\x7fELF",
    b"MZ",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
)
_SKILL_MAX_FILES = 200
_SKILL_MAX_BYTES = 10 * 1024 * 1024
_UNFILLED_EXTRA_KEYS = frozenset({"remaining_iterations", "answer_text", "task"})
_LITEAGENT_BUILTIN_CODE_FILES = frozenset(
    {
        "tools/files.py",
        "tools/shell.py",
        "tools/web.py",
        "rails/skills.py",
        "rails/subagents.py",
        "rails/jev_gate.py",
    }
)
_LITEAGENT_RESERVED_RAILS = frozenset({"skills", "subagents"})
_LITEAGENT_FILE_TOOL_NAMES = frozenset({"list_files", "read_file", "write_file", "delete_file"})
_LITEAGENT_RESERVED_TOOLS = _LITEAGENT_FILE_TOOL_NAMES | frozenset({"read_skill", "delegate"})
_RESOLVE_TIMEOUT_SECONDS = 10.0
_TOOL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


@functools.lru_cache(maxsize=1)
def _liteagent_shipped_builtin_bytes() -> Mapping[str, bytes]:
    shipped: dict[str, bytes] = {}
    try:
        from corsi.harness.liteagent import RESOURCES
    except ImportError:
        return shipped
    res_root = Path(RESOURCES)
    if not res_root.is_dir():
        return shipped
    for py_path in sorted(res_root.rglob("*.py")):
        rel = py_path.relative_to(res_root).as_posix()
        try:
            shipped[rel] = py_path.read_bytes()
        except OSError:
            continue
    return shipped


def _is_safe_relative_path(rel: str) -> bool:
    if not rel or rel.startswith("/"):
        return False
    if "\x00" in rel or "\\" in rel:
        return False
    parts = PurePosixPath(rel).parts
    if not parts or any(part in ("..", "") or ":" in part for part in parts):
        return False
    return True


@functools.lru_cache(maxsize=1)
def _liteagent_builtin_tool_names() -> frozenset[str]:
    names = set(_LITEAGENT_RESERVED_TOOLS)
    try:
        from corsi.harness.liteagent import RESOURCES
    except ImportError:
        return frozenset(names)
    tools_dir = Path(RESOURCES) / "tools"
    if not tools_dir.is_dir():
        return frozenset(names)
    for py_file in sorted(tools_dir.glob("*.py")):
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=py_file.name)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(t, ast.Name) and t.id == "TOOLS" for t in node.targets):
                continue
            try:
                schemas = ast.literal_eval(node.value)
            except (ValueError, TypeError):
                continue
            if isinstance(schemas, list):
                for entry in schemas:
                    if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                        names.add(entry["name"])
    return frozenset(names)


@dataclass(frozen=True, slots=True)
class VerificationCheck:
    """Result of one static verification check."""

    name: str
    status: str
    error: str = ""


def _failed(name: str, error: Any) -> VerificationCheck:
    return VerificationCheck(name=name, status="failed", error=str(error))


def package_checks(
    role: str,
    files: Mapping[str, bytes],
    *,
    package_root: str = "",
    layout: str = "auto",
    policy: str = "code",
    changed_rails: Collection[str] | None = None,
) -> list[VerificationCheck]:
    """Run all static checks on an in-memory candidate package; returns only failed/skipped checks."""
    scoped = package_files(files, package_root=package_root)
    path_failures: list[VerificationCheck] = []
    for rel in sorted(scoped):
        if not _is_safe_relative_path(rel):
            path_failures.append(_failed(f"path_safety:{role}:{rel}", f"unsafe or traversal candidate path: {rel!r}"))
    if path_failures:
        return path_failures
    try:
        surfaces = read_surfaces(scoped, layout=layout)
    except SurfaceError as exc:
        return [_failed(f"harness_load:{role}", exc)]

    failures: list[VerificationCheck] = []
    scanned: set[str] = set()

    # 1. Skill checks (name + frontmatter + unsafe files/scripts + size limits)
    for skill in surfaces.skills:
        if not _SKILL_NAME_RE.fullmatch(skill.name):
            failures.append(
                _failed(
                    f"skill_name:{role}:{skill.name}",
                    f"invalid LiteAgent skill directory name {skill.name!r} (allowed: letters, digits, '_', '-')",
                )
            )
        skill_err = validate_skill_md(skill.name, skill.files.get("SKILL.md", ""))
        if skill_err:
            failures.append(_failed(f"skill_md:{role}:{skill.name}", skill_err))
        unsafe_skill_errs, skill_py = _unsafe_skill(scoped, skill.directory)
        scanned.update(skill_py)
        if unsafe_skill_errs:
            failures.append(_failed(f"skill_safety:{role}:{skill.name}", "; ".join(unsafe_skill_errs)))

    shipped_builtins = _liteagent_shipped_builtin_bytes()

    # 2. Tool & rail AST safety + rail runtime contract checks
    for surface in CODE_SURFACES:
        for item in surfaces.items(surface):
            scanned.add(item.file)
            is_unmodified_builtin = (
                item.file in _LITEAGENT_BUILTIN_CODE_FILES
                and item.file in shipped_builtins
                and scoped.get(item.file) == shipped_builtins[item.file]
            )
            if not is_unmodified_builtin:
                code_errs = _unsafe_code(item.file, item.text)
                if code_errs:
                    failures.append(_failed(f"{surface}_safety:{role}:{item.file}", "; ".join(code_errs)))
            if surface == "rail":
                if changed_rails is None or item.file in changed_rails:
                    failures.extend(rail_contract_check(role, item.file, item.text))

    # 2b. Scan ALL remaining non-builtin (or tampered built-in) .py files
    for rel, raw in sorted(scoped.items()):
        if rel in scanned or not rel.endswith(".py"):
            continue
        is_builtin_path = rel in _LITEAGENT_BUILTIN_CODE_FILES or rel.startswith(
            ("runtime/", "middleware/", "sub_agents/")
        )
        if is_builtin_path and rel in shipped_builtins and raw == shipped_builtins[rel]:
            continue
        scanned.add(rel)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            failures.append(_failed(f"code_safety:{role}:{rel}", f"non-UTF-8 python file: {exc}"))
            continue
        code_errs = _unsafe_code(rel, text)
        if code_errs:
            failures.append(_failed(f"code_safety:{role}:{rel}", "; ".join(code_errs)))

    # 3. LiteAgent contract checks
    failures.extend(_liteagent_checks(role, scoped, surfaces))
    if not failures and policy == "code":
        failures.extend(_liteagent_resolve_checks(role, scoped, surfaces))

    # 4. General compile / parse checks for remaining files
    failures.extend(_parse_checks(role, scoped, scanned))
    return failures


def rail_contract_check(role: str, rail_file: str, text: str) -> list[VerificationCheck]:
    """Verify a rail does not use nonexistent host ctx.extra attributes or broken force-finish calls."""
    try:
        tree = ast.parse(text, filename=rail_file)
    except SyntaxError:
        return []
    reads, writes = _extra_keys(tree)
    errors: list[str] = []
    unfilled = sorted((reads - writes) & _UNFILLED_EXTRA_KEYS)
    if unfilled:
        errors.append(f"Host does not populate ctx.extra keys {unfilled}; derive rail-owned state from hooks")
    if "_next_model_tool_choice" in (reads | writes):
        errors.append("Host does not consume _next_model_tool_choice; use supported callback control APIs")
    has_ctx_extra = bool(reads or writes)
    if not has_ctx_extra:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "extra":
                if isinstance(node.value, ast.Name) and node.value.id in ("ctx", "context"):
                    has_ctx_extra = True
                    break
    if has_ctx_extra and not unfilled and "_next_model_tool_choice" not in (reads | writes):
        errors.append("LiteAgent AgentCallbackContext has no '.extra' attribute; store rail state on self or session")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "after_model_call":
            errors.extend(_force_finish_errors(node))
    if errors:
        return [_failed(f"rail_runtime_contract:{role}:{rail_file}", "; ".join(errors))]
    return []


_ALLOWED_INTERNAL_IMPORTS = frozenset(
    {
        "corsi.harness.liteagent.resources.runtime.rail_base",
        "corsi.harness.liteagent.resources.runtime.agent",
        "runtime.rail_base",
        "runtime.agent",
    }
)


def _is_unsafe_import(mod: str) -> bool:
    if not mod or mod in _ALLOWED_INTERNAL_IMPORTS:
        return False
    parts = mod.split(".")
    for idx in range(1, len(parts) + 1):
        if ".".join(parts[:idx]) in _UNSAFE_IMPORTS:
            return True
    return False


def _unsafe_code(file: str, text: str) -> list[str]:
    try:
        tree = ast.parse(text, filename=file)
    except SyntaxError as exc:
        return [f"python parse failed in {file}: {exc}"]
    errors: list[str] = []
    safe_getattr_nodes: set[int] = set()
    unsafe_getattr_attrs = _UNSAFE_DUNDER_ATTRS | _UNSAFE_CALLS | _UNSAFE_ATTR_CALLS
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            if len(node.args) >= 2:
                attr_arg = node.args[1]
                if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                    attr_name = attr_arg.value
                    is_dunder = attr_name.startswith("__") and attr_name.endswith("__")
                    if not is_dunder and attr_name not in unsafe_getattr_attrs:
                        safe_getattr_nodes.add(id(node.func))
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                errors.append(f"relative import not allowed in {file}")
            base = node.module or ""
            if base:
                modules.append(base)
            if base not in _ALLOWED_INTERNAL_IMPORTS:
                for alias in node.names:
                    if alias.name in _UNSAFE_CALLS or alias.name in _UNSAFE_ATTR_CALLS:
                        errors.append(f"dangerous import '{alias.name}' in {file}")
                    target_mod = f"{base}.{alias.name}" if base else alias.name
                    modules.append(target_mod)
        for mod in modules:
            if _is_unsafe_import(mod):
                errors.append(f"dangerous import '{mod}' in {file}")
        if isinstance(node, ast.Name) and node.id in _UNSAFE_NAME_REFS and id(node) not in safe_getattr_nodes:
            errors.append(f"dangerous reference '{node.id}' in {file}")
        if isinstance(node, ast.Attribute):
            if node.attr in _UNSAFE_DUNDER_ATTRS:
                errors.append(f"dangerous attribute '{node.attr}' in {file}")
            elif node.attr in _UNSAFE_ATTR_CALLS:
                qname = _qualified_name(node) or node.attr
                errors.append(f"dangerous attribute '{qname}' in {file}")
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in _UNSAFE_CALLS:
                    errors.append(f"dangerous call '{func.id}' in {file}")
                elif func.id == "getattr" and id(func) not in safe_getattr_nodes:
                    errors.append(f"dangerous getattr in {file}")
            elif isinstance(func, ast.Attribute):
                if isinstance(func.value, ast.Name) and func.value.id in ("builtins", "__builtins__"):
                    if func.attr in _UNSAFE_CALLS:
                        errors.append(f"dangerous call '{func.attr}' in {file}")
    return errors


def _unsafe_skill(files: Mapping[str, bytes], skill_dir: str) -> tuple[list[str], set[str]]:
    prefix = f"{skill_dir}/"
    errors: list[str] = []
    scanned: set[str] = set()
    if f"{prefix}SKILL.md" not in files:
        errors.append("missing SKILL.md")
    file_count = 0
    total_bytes = 0
    prefix_len = len(prefix)
    for path in sorted(files):
        if not path.startswith(prefix):
            continue
        inner = path[prefix_len:]
        parts = PurePosixPath(inner).parts
        if any(part.startswith(".") for part in parts):
            errors.append(f"hidden path not allowed: {path}")
        raw = files.get(path, b"")
        file_count += 1
        total_bytes += len(raw)
        suffix = PurePosixPath(path).suffix.lower()
        if suffix in _SKILL_FORBIDDEN_SUFFIXES:
            errors.append(f"forbidden executable file type: {path}")
        elif raw.startswith(_EXECUTABLE_MAGICS):
            errors.append(f"forbidden executable binary header: {path}")
        elif raw.startswith(b"#!") and suffix != ".py":
            errors.append(f"forbidden executable shebang script: {path}")
        if suffix == ".py":
            scanned.add(path)
            errors.extend(_unsafe_skill_script(path, raw))
    if file_count > _SKILL_MAX_FILES:
        errors.append(f"file count {file_count} exceeds limit {_SKILL_MAX_FILES}")
    if total_bytes > _SKILL_MAX_BYTES:
        errors.append(f"total size {total_bytes} exceeds limit {_SKILL_MAX_BYTES}")
    return errors, scanned


def _unsafe_skill_script(path: str, raw: bytes) -> list[str]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"python parse failed in {path}: {exc}"]
    return _unsafe_code(path, text)


def _qualified_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _qualified_name(node.value)
        return f"{owner}.{node.attr}" if owner else node.attr
    return ""


def _liteagent_checks(role: str, files: Mapping[str, bytes], surfaces: HarnessSurfaces) -> list[VerificationCheck]:
    from corsi.harness.components import validate_agent

    failures: list[VerificationCheck] = []
    raw_cfg = files.get("agent.yaml", b"")
    try:
        cfg = yaml.safe_load(raw_cfg.decode("utf-8")) or {}
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        return [_failed(f"yaml_parse:{role}/agent.yaml", exc)]
    try:
        cfg = validate_agent(raw_cfg)
    except (ValueError, yaml.YAMLError) as exc:
        failures.append(_failed(f"agent_config:{role}", exc))
        if not isinstance(cfg, dict):
            cfg = {}
    prompts_cfg = cfg.get("prompts", {})
    if not isinstance(prompts_cfg, dict) or set(prompts_cfg) - {"system"}:
        failures.append(_failed(f"agent_config:{role}", "agent.yaml prompts may only select 'system'"))
    else:
        sys_path = str(prompts_cfg.get("system") or "prompts/system.md").lstrip("./")
        if not files.get(sys_path, b"").strip():
            failures.append(_failed(f"agent_config:{role}", f"selected prompt {sys_path!r} is missing or empty"))
    selected_skills = cfg.get("skills") if isinstance(cfg.get("skills"), list) else []
    available_skills = set(surfaces.names("skill"))
    missing_skills = sorted(str(s) for s in selected_skills if str(s) not in available_skills)
    if missing_skills:
        failures.append(
            _failed(f"agent_config:{role}", f"agent.yaml selects unknown LiteAgent skills: {missing_skills}")
        )

    selected_rails = cfg.get("rails") if isinstance(cfg.get("rails"), list) else []
    bad_rails = sorted(_LITEAGENT_RESERVED_RAILS.intersection(str(r) for r in selected_rails))
    if bad_rails:
        failures.append(_failed(f"agent_config:{role}", f"cannot select reserved LiteAgent rails: {bad_rails}"))
    missing_rails = sorted(str(r) for r in selected_rails if f"rails/{r}.py" not in files)
    if missing_rails:
        failures.append(_failed(f"agent_config:{role}", f"agent.yaml selects missing LiteAgent rails: {missing_rails}"))

    selected_tools = cfg.get("tools") if isinstance(cfg.get("tools"), list) else []
    bad_tools = sorted(_LITEAGENT_RESERVED_TOOLS.intersection(str(t) for t in selected_tools))
    if bad_tools:
        failures.append(_failed(f"agent_config:{role}", f"cannot select reserved LiteAgent tools: {bad_tools}"))

    builtin_tool_names = _liteagent_builtin_tool_names()
    declared_tools: set[str] = set()
    checked_tool_files: set[str] = set()
    for tool_item in surfaces.tools:
        checked_tool_files.add(tool_item.file)
        if tool_item.name.startswith("_"):
            failures.append(
                _failed(f"tool_schema:{role}:{tool_item.name}", f"tool module {tool_item.file!r} cannot start with '_'")
            )
        tool_errs, names = _liteagent_tool_ast(tool_item.file, tool_item.text)
        for err in tool_errs:
            failures.append(_failed(f"tool_schema:{role}:{tool_item.name}", err))
        is_builtin_file = tool_item.file in _LITEAGENT_BUILTIN_CODE_FILES
        for name in names:
            if not is_builtin_file and name in builtin_tool_names:
                failures.append(
                    _failed(
                        f"tool_schema:{role}:{tool_item.name}",
                        f"duplicate tool name {name!r} collides with built-in LiteAgent tool",
                    )
                )
            elif name in declared_tools:
                failures.append(_failed(f"tool_schema:{role}:{tool_item.name}", f"duplicate tool name {name!r}"))
            declared_tools.add(name)

    # LiteAgent workspace.selected_tools scans ALL top-level tools/*.py (including tools/__init__.py).
    for rel, raw in sorted(files.items()):
        parts = PurePosixPath(rel).parts
        is_top_tool = len(parts) == 2 and parts[0] == "tools" and rel.endswith(".py")
        if not is_top_tool or rel in checked_tool_files:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            failures.append(_failed(f"tool_schema:{role}:{rel}", f"non-UTF-8 tool module: {exc}"))
            continue
        is_files_module = rel == "tools/files.py"
        tool_errs, names = _liteagent_tool_ast(rel, text, require_handlers=not is_files_module)
        for err in tool_errs:
            failures.append(_failed(f"tool_schema:{role}:{rel}", err))
        for name in names:
            if is_files_module:
                if name not in _LITEAGENT_FILE_TOOL_NAMES:
                    failures.append(
                        _failed(f"tool_schema:{role}:{rel}", f"{rel} is reserved for task file tools (got {name!r})")
                    )
                continue
            if name in declared_tools:
                failures.append(_failed(f"tool_schema:{role}:{rel}", f"duplicate tool name {name!r}"))
            declared_tools.add(name)

    unknown_tools = sorted(str(t) for t in selected_tools if str(t) not in declared_tools)
    if unknown_tools:
        failures.append(_failed(f"agent_config:{role}", f"agent.yaml selects unknown LiteAgent tools: {unknown_tools}"))

    for rail_item in surfaces.rails:
        if rail_item.name.startswith("_"):
            failures.append(
                _failed(f"rail_schema:{role}:{rail_item.name}", f"rail module {rail_item.file!r} cannot start with '_'")
            )
        rail_err = _liteagent_rail_ast(rail_item.file, rail_item.text)
        if rail_err:
            failures.append(_failed(f"rail_schema:{role}:{rail_item.name}", rail_err))
    return failures


def _liteagent_tool_ast(file: str, text: str, *, require_handlers: bool = True) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(text, filename=file)
    except SyntaxError:
        return [], []
    declarations = []
    async_defs: dict[str, ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef):
            async_defs[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "TOOLS":
                    declarations.append(node.value)
    if len(declarations) != 1:
        return [f"{file} must declare one literal TOOLS list"], []
    try:
        schemas = ast.literal_eval(declarations[0])
    except (ValueError, TypeError):
        return [f"{file} TOOLS must be a literal list of dicts"], []
    if not isinstance(schemas, list) or not schemas:
        return [f"{file} must declare a non-empty TOOLS list"], []
    errors: list[str] = []
    names: list[str] = []
    for schema in schemas:
        if not isinstance(schema, dict):
            errors.append(f"{file} TOOLS entry must be a dict")
            continue
        name = schema.get("name")
        desc = schema.get("description")
        params = schema.get("parameters")
        if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
            errors.append(f"{file} has invalid tool name {name!r}")
            continue
        if name in _LITEAGENT_RESERVED_TOOLS and file != "tools/files.py":
            errors.append(f"{file} redeclares reserved tool {name!r}")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{file} tool {name!r} requires a non-empty description")
        schema_err = _input_schema_error(params)
        if schema_err:
            errors.append(f"{file} tool {name!r}: {schema_err}")
        if require_handlers:
            fn_node = async_defs.get(name)
            if fn_node is None:
                errors.append(f"{file} tool {name!r} requires an async def {name}(args, invocation) function")
            else:
                pos_count = len(fn_node.args.posonlyargs) + len(fn_node.args.args)
                min_args = pos_count - len(fn_node.args.defaults)
                has_vararg = fn_node.args.vararg is not None
                if min_args > 2 or (not has_vararg and pos_count < 2):
                    errors.append(f"{file} tool {name!r} must accept (args, invocation) as two positional arguments")
        names.append(name)
    return errors, names


def _liteagent_rail_ast(file: str, text: str) -> str:
    try:
        tree = ast.parse(text, filename=file)
    except SyntaxError:
        return ""
    bound: set[str] = set()

    def _collect_bound(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                bound.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bound.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                bound.add(node.target.id)
            elif isinstance(node, ast.Try):
                _collect_bound(node.body)
                for handler in node.handlers:
                    _collect_bound(handler.body)
                _collect_bound(node.orelse)
                _collect_bound(node.finalbody)

    _collect_bound(tree.body)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Rail":
            if not node.bases:
                return f"{file} class Rail must inherit from AgentRail"
            for base in node.bases:
                root_name: str | None = None
                if isinstance(base, ast.Name):
                    root_name = base.id
                elif isinstance(base, ast.Attribute):
                    cur: ast.AST = base
                    while isinstance(cur, ast.Attribute):
                        cur = cur.value
                    if isinstance(cur, ast.Name):
                        root_name = cur.id
                if root_name is not None and root_name not in bound:
                    return f"{file} class Rail base {root_name!r} is not imported or defined (import AgentRail)"
            return ""
    return f"{file} must export a top-level class Rail(AgentRail)"


_LITEAGENT_RESOLVE_SCRIPT = r"""
import importlib.util, inspect, json, sys
from pathlib import Path

root = Path(sys.argv[1])
items = json.loads(sys.argv[2])
from runtime.rail_base import AgentRail as RuntimeAgentRail
from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail as NativeAgentRail
bases = [RuntimeAgentRail] if RuntimeAgentRail is NativeAgentRail else [RuntimeAgentRail, NativeAgentRail]

errors = []
for idx, (kind, name, rel) in enumerate(items):
    mod_name = f"_wallace_sub_{kind}_{idx}_{name}"
    try:
        spec = importlib.util.spec_from_file_location(mod_name, root / rel)
        if spec is None or spec.loader is None:
            errors.append([rel, "cannot create module spec"])
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        if kind == "rail":
            rail_cls = getattr(module, "Rail", None)
            if not (isinstance(rail_cls, type) and any(issubclass(rail_cls, b) and rail_cls is not b for b in bases)):
                errors.append([rel, "class Rail must inherit from AgentRail"])
                continue
            rail_cls()
        else:
            for entry in getattr(module, "TOOLS", ()):
                if not isinstance(entry, dict) or not entry.get("name"):
                    continue
                fn_name = str(entry["name"])
                if not inspect.iscoroutinefunction(getattr(module, fn_name, None)):
                    errors.append([rel, f"tool {fn_name!r} must be an async def coroutine function"])
    except BaseException as exc:
        errors.append([rel, f"{type(exc).__name__}: {exc}"])
    finally:
        sys.modules.pop(mod_name, None)
print(json.dumps(errors))
"""


def _liteagent_resolve_checks(
    role: str,
    files: Mapping[str, bytes],
    surfaces: HarnessSurfaces,
) -> list[VerificationCheck]:
    """Load and instantiate safe LiteAgent rails/tools in an isolated subprocess with timeout."""
    from corsi.harness.liteagent import RESOURCES

    items_to_check: list[tuple[str, str, str]] = []
    for surface in CODE_SURFACES:
        for item in surfaces.items(surface):
            if item.file not in _LITEAGENT_BUILTIN_CODE_FILES:
                items_to_check.append((surface, item.name, item.file))
    if not items_to_check:
        return []

    res_dir = str(Path(RESOURCES).resolve())
    repo_root = str(Path(__file__).resolve().parents[3])
    existing_pp = os.environ.get("PYTHONPATH", "")
    pp_parts = [res_dir, repo_root] + ([existing_pp] if existing_pp else [])
    allowed_env_keys = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")

    with tempfile.TemporaryDirectory(prefix="wallace_lite_check_") as tmp:
        env = {k: os.environ[k] for k in allowed_env_keys if k in os.environ}
        env["PYTHONPATH"] = os.pathsep.join(pp_parts)
        env["HOME"] = tmp
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        root = Path(tmp) / "pkg"
        root.mkdir(parents=True, exist_ok=True)
        resolved_root = root.resolve()
        for rel, content in files.items():
            if not _is_safe_relative_path(rel):
                return [_failed(f"path_safety:{role}:{rel}", f"unsafe or traversal candidate path: {rel!r}")]
            target = (root / rel).resolve()
            if not target.is_relative_to(resolved_root):
                return [_failed(f"path_safety:{role}:{rel}", f"candidate path escapes package root: {rel!r}")]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        try:
            proc = subprocess.run(
                [sys.executable, "-c", _LITEAGENT_RESOLVE_SCRIPT, str(root), json.dumps(items_to_check)],
                capture_output=True,
                text=True,
                timeout=_RESOLVE_TIMEOUT_SECONDS,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return [
                _failed(
                    f"harness_resolve:{role}",
                    f"candidate rail/tool resolution timed out after {_RESOLVE_TIMEOUT_SECONDS}s",
                )
            ]
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            return [_failed(f"harness_resolve:{role}", f"subprocess failed: {detail[:500]}")]
        last_line = (proc.stdout or "").strip().splitlines()[-1:] or [""]
        try:
            parsed = json.loads(last_line[0])
        except ValueError:
            return [_failed(f"harness_resolve:{role}", "invalid JSON output from resolve subprocess")]
        return [_failed(f"harness_resolve:{role}:{rel}", msg) for rel, msg in parsed]


def _parse_checks(role: str, files: Mapping[str, bytes], scanned: set[str]) -> list[VerificationCheck]:
    failures: list[VerificationCheck] = []
    for rel, raw in sorted(files.items()):
        if rel in scanned:
            continue
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix not in (".py", ".yaml", ".yml", ".json"):
            continue
        try:
            text = raw.decode("utf-8")
            if suffix == ".py":
                compile(text, rel, "exec")
            elif suffix in (".yaml", ".yml"):
                yaml.safe_load(text)
            elif suffix == ".json":
                json.loads(text)
        except Exception as exc:
            kind = "python_compile" if suffix == ".py" else ("json_parse" if suffix == ".json" else "yaml_parse")
            failures.append(_failed(f"{kind}:{role}/{rel}", exc))
    return failures


def _input_schema_error(schema: Any) -> str:
    if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
        schema = schema.model_json_schema()
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "tool input_params must be a JSON Schema with top-level type: object"
    properties = schema.get("properties")
    if properties is not None and not isinstance(properties, dict):
        return "tool input_params.properties must be a mapping"
    props = properties or {}
    required = schema.get("required") or []
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        return "tool input_params.required must be a list of strings"
    missing = [item for item in required if item not in props]
    if missing:
        return f"tool input_params.required references unknown properties: {missing}"
    return ""


def _extra_keys(tree: ast.AST) -> tuple[set[str], set[str]]:
    reads: set[str] = set()
    writes: set[str] = set()
    for node in ast.walk(tree):
        owner = None
        key = None
        target_set = None
        if isinstance(node, ast.Subscript):
            owner = node.value
            key = node.slice
            target_set = writes if isinstance(node.ctx, ast.Store) else reads
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            if node.func.attr in ("get", "pop", "setdefault"):
                owner = node.func.value
                key = node.args[0]
                target_set = writes if node.func.attr == "setdefault" else reads
        if owner is not None and isinstance(owner, ast.Attribute) and owner.attr == "extra":
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and target_set is not None:
                target_set.add(key.value)
    return reads, writes


def _force_finish_errors(hook: ast.AST) -> list[str]:
    calls = []
    for node in ast.walk(hook):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "request_force_finish":
                calls.append(node)
    if not calls:
        return []
    errors: list[str] = []
    checks_tool_calls = any(isinstance(node, ast.Attribute) and node.attr == "tool_calls" for node in ast.walk(hook))
    if not checks_tool_calls:
        errors.append("after_model_call must not force-finish before checking response.tool_calls")
    for call in calls:
        arg = call.args[0] if call.args else None
        is_raw_response = (
            isinstance(arg, ast.Attribute)
            and arg.attr == "response"
            and isinstance(arg.value, ast.Attribute)
            and arg.value.attr == "inputs"
        )
        if is_raw_response:
            errors.append(
                "request_force_finish cannot return the raw model response; "
                "return a serializable result containing response.content"
            )
    return errors
