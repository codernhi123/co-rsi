# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static AST contract validator and default LiteAgent Memory Rail template for MemEvolve."""

from __future__ import annotations

import ast
import json
from typing import Any

import yaml

from corsi.algorithm.memevolve.policy import RAIL_NAME

MAX_PROVIDER_CODE_CHARS = 64_000
MAX_STORE_BYTES = 200_000

_FORBIDDEN_IMPORTS = frozenset(
    {
        "builtins",
        "ctypes",
        "ftplib",
        "http",
        "httpx",
        "importlib",
        "inspect",
        "marshal",
        "multiprocessing",
        "os",
        "pickle",
        "pkgutil",
        "pty",
        "requests",
        "resource",
        "runpy",
        "shelve",
        "shutil",
        "signal",
        "smtplib",
        "socket",
        "subprocess",
        "sys",
        "urllib",
        "urllib3",
    }
)
_FORBIDDEN_CALLS = frozenset({"__import__", "compile", "eval", "exec", "globals", "locals", "vars"})
_FORBIDDEN_ATTR_CALLS = frozenset({"popen", "rmdir", "system", "unlink"})
_FORBIDDEN_DUNDER_NAMES = frozenset(
    {
        "__builtins__",
        "__code__",
        "__globals__",
        "__import__",
        "__loader__",
        "__spec__",
        "__subclasses__",
    }
)
_ASYNC_LIFECYCLE_HOOKS = frozenset(
    {"before_model_call", "after_model_call", "before_tool_call", "after_tool_call"}
)


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _init_requires_args(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    args = func.args
    positional = len(args.posonlyargs) + len(args.args)
    required_positional = max(0, positional - 1 - len(args.defaults))
    required_kwonly = sum(default is None for default in args.kw_defaults)
    return required_positional > 0 or required_kwonly > 0


def validate_provider_code(code: str) -> list[str]:
    """Run static syntax, interface, and safety checks on evolved LiteAgent memory rail code."""
    issues: list[str] = []
    if not isinstance(code, str) or not code.strip():
        return ["Provider code must be a nonempty Python module."]
    if "\x00" in code:
        issues.append("Provider code must not contain NUL bytes.")
    if len(code) > MAX_PROVIDER_CODE_CHARS:
        issues.append(f"Provider code exceeds limit ({len(code)} > {MAX_PROVIDER_CODE_CHARS} chars).")
    if issues:
        return issues

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    rail_class: ast.ClassDef | None = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Rail":
            rail_class = node
            break

    if rail_class is None:
        issues.append("Module must define a top-level class `Rail(AgentRail)`.")
    else:
        bases = {_base_name(base) for base in rail_class.bases}
        if "AgentRail" not in bases:
            issues.append("Top-level `Rail` class must inherit from `AgentRail`.")
        methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for item in rail_class.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                methods[item.name] = item
        if "__init__" in methods and _init_requires_args(methods["__init__"]):
            issues.append("`Rail.__init__` must be callable with zero required arguments (`Rail()`).")
        if "init" in methods and isinstance(methods["init"], ast.AsyncFunctionDef):
            issues.append("`Rail.init` must be synchronous (`def init(self, agent)`), not `async def`.")
        for hook_name in sorted(_ASYNC_LIFECYCLE_HOOKS):
            hook = methods.get(hook_name)
            if hook is not None and not isinstance(hook, ast.AsyncFunctionDef):
                issues.append(f"`Rail.{hook_name}` must be asynchronous (`async def {hook_name}(self, ctx)`).")
        lifecycle_hooks = {"init", *_ASYNC_LIFECYCLE_HOOKS}
        if not lifecycle_hooks.intersection(methods):
            issues.append("`Rail` must implement at least `init` or `before_model_call` to inject memory.")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _FORBIDDEN_IMPORTS:
                    issues.append(f"Disallowed import `{alias.name}` in memory provider.")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in _FORBIDDEN_IMPORTS:
                issues.append(f"Disallowed import from `{node.module}` in memory provider.")
        elif isinstance(node, ast.Name) and node.id in _FORBIDDEN_DUNDER_NAMES:
            issues.append(f"Disallowed reflection reference `{node.id}` in memory provider.")
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_DUNDER_NAMES:
            issues.append(f"Disallowed reflection attribute `{node.attr}` in memory provider.")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
                issues.append(f"Disallowed builtin call `{node.func.id}` in memory provider.")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in _FORBIDDEN_ATTR_CALLS:
                issues.append(f"Disallowed attribute call `{node.func.attr}` in memory provider.")

    return issues


def validate_memory_store(
    raw: bytes | str | dict[str, Any] | list[Any],
    *,
    max_entries: int = 64,
    max_store_bytes: int = MAX_STORE_BYTES,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate and normalize structured JSON memory store payload."""
    parsed: Any = raw
    if isinstance(raw, bytes):
        if len(raw) > max_store_bytes:
            return None, [f"Memory store exceeds {max_store_bytes} bytes."]
        if b"\x00" in raw:
            return None, ["Memory store must not contain NUL bytes."]
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            return None, [f"Memory store is not valid UTF-8 JSON: {exc}"]
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_store_bytes:
            return None, [f"Memory store exceeds {max_store_bytes} bytes."]
        if "\x00" in raw:
            return None, ["Memory store must not contain NUL bytes."]
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            return None, [f"Memory store is not valid JSON: {exc}"]

    if isinstance(parsed, list):
        parsed = {"schema_version": 1, "entries": parsed, "metadata": {}}
    if not isinstance(parsed, dict):
        return None, ["Memory store must be a JSON object or entry list."]

    entries = parsed.get("entries")
    if entries is None:
        parsed = dict(parsed, entries=[])
        entries = parsed["entries"]
    if not isinstance(entries, list):
        return None, ["Memory store `entries` must be a JSON list."]
    if len(entries) > max_entries:
        return None, [f"Memory store exceeds max_entries ({len(entries)} > {max_entries})."]

    serialized = json.dumps(parsed, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(serialized) > max_store_bytes:
        return None, [f"Serialized memory store exceeds {max_store_bytes} bytes."]
    if b"\x00" in serialized:
        return None, ["Serialized memory store contains NUL bytes."]
    return parsed, []


def ensure_memory_rail_enabled(agent_yaml_bytes: bytes, rail_name: str = RAIL_NAME) -> bytes:
    """Add `rail_name` to `agent.yaml` rails list while preserving existing resource selections."""
    data = yaml.safe_load(agent_yaml_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("agent.yaml must be a YAML mapping")
    rails = list(data.get("rails") or [])
    if rail_name not in rails:
        rails.append(rail_name)
    updated = dict(data)
    updated["rails"] = rails
    return yaml.safe_dump(updated, sort_keys=False, allow_unicode=True).encode("utf-8")


DEFAULT_MEMORY_RAIL_TEMPLATE = '''# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Baseline MemEvolve LiteAgent Memory Rail implementing BEGIN and IN phase retrieval."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

try:
    from runtime.rail_base import AgentRail
except ImportError:
    from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail

STORE_RELATIVE_PATH = "middleware/memory_store.json"
TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall((text or "").lower())


class BaselineMemoryProvider:
    """Modular BM25-like memory provider with BEGIN (planning) and IN (execution) retrieval."""

    def __init__(self, store_path: Path, *, top_k: int = 4, min_score: float = 0.05) -> None:
        self.store_path = store_path
        self.top_k = top_k
        self.min_score = min_score
        self.entries: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {}

    def initialize(self) -> None:
        if not self.store_path.is_file():
            self.entries = []
            return
        try:
            payload = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.entries = []
            return
        if isinstance(payload, list):
            raw_entries = payload
            self.metadata = {}
        elif isinstance(payload, dict):
            raw_entries = payload.get("entries", [])
            self.metadata = dict(payload.get("metadata") or {})
        else:
            raw_entries = []
            self.metadata = {}
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_entries):
            if isinstance(item, str) and item.strip():
                normalized.append({"id": f"m{idx}", "content": item.strip(), "phase": "both", "tags": []})
            elif isinstance(item, dict) and str(item.get("content") or "").strip():
                normalized.append(item)
        self.entries = normalized

    def provide_memory(self, query: str, context: str = "", phase: str = "begin") -> list[dict[str, Any]]:
        if not self.entries:
            return []
        query_terms = _tokenize(f"{query} {context}")
        if not query_terms:
            return self.entries[: self.top_k]
        query_counts = Counter(query_terms)
        doc_tokens = []
        df: Counter[str] = Counter()
        for entry in self.entries:
            text_blob = " ".join(
                [
                    str(entry.get("title") or ""),
                    str(entry.get("content") or ""),
                    " ".join(str(tag) for tag in (entry.get("tags") or ())),
                ]
            )
            tokens = _tokenize(text_blob)
            doc_tokens.append(tokens)
            for term in set(tokens):
                df[term] += 1
        num_docs = len(self.entries)
        scored: list[tuple[float, int, dict[str, Any]]] = []
        for idx, (entry, tokens) in enumerate(zip(self.entries, doc_tokens, strict=False)):
            entry_phase = str(entry.get("phase") or "both").lower()
            if entry_phase not in ("both", phase.lower()):
                continue
            tf = Counter(tokens)
            score = 0.0
            for term, q_weight in query_counts.items():
                if term in tf:
                    idf = math.log(1.0 + (num_docs - df[term] + 0.5) / (df[term] + 0.5))
                    score += q_weight * idf * (tf[term] / (tf[term] + 1.5))
            weight = float(entry.get("importance", 1.0) or 1.0)
            final_score = score * max(0.1, weight)
            if final_score >= self.min_score:
                scored.append((final_score, -idx, entry))
        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [entry for _, _, entry in scored[: self.top_k]]

    @staticmethod
    def format_guidance(memories: list[dict[str, Any]], *, heading: str) -> str:
        if not memories:
            return ""
        lines = [f"## {heading}"]
        for idx, item in enumerate(memories, 1):
            title = str(item.get("title") or "").strip()
            content = str(item.get("content") or "").strip()
            lines.append(f"{idx}. {title}: {content}" if title else f"{idx}. {content}")
        return "\\n".join(lines)


class Rail(AgentRail):
    """LiteAgent Rail bridging MemEvolve BEGIN and IN memory retrieval."""

    def __init__(self) -> None:
        self._provider: BaselineMemoryProvider | None = None
        self._injected_in_turns: set[int] = set()

    def _ensure_provider(self, root: Path) -> BaselineMemoryProvider:
        if self._provider is None:
            self._provider = BaselineMemoryProvider(root / STORE_RELATIVE_PATH)
            self._provider.initialize()
        return self._provider

    def init(self, agent) -> None:
        agent_ctx = agent.config["context"]
        provider = self._ensure_provider(Path(agent_ctx.workspace.root))
        memories = provider.provide_memory(agent_ctx.question, phase="begin")
        guidance = provider.format_guidance(memories, heading="Retrieved Memory Guidance")
        if guidance:
            agent_ctx.workspace.system_prompt += "\\n\\n" + guidance

    async def before_model_call(self, ctx) -> None:
        agent_ctx = ctx.config["context"]
        if agent_ctx.turn <= 1 or agent_ctx.turn in self._injected_in_turns:
            return
        self._injected_in_turns.add(agent_ctx.turn)
        provider = self._ensure_provider(Path(agent_ctx.workspace.root))
        recent_obs = " ".join(
            str(item.get("result") or "")[:300] for item in (agent_ctx.tool_history or ())[-2:]
        )
        if not recent_obs.strip():
            return
        memories = provider.provide_memory(agent_ctx.question, context=recent_obs, phase="in")
        guidance = provider.format_guidance(memories, heading="Contextual Execution Memory")
        if not guidance or not ctx.inputs.messages:
            return
        start_tag = "<!-- MEMEVOLVE_IN_START -->"
        end_tag = "<!-- MEMEVOLVE_IN_END -->"
        block = f"{start_tag}\\n{guidance}\\n{end_tag}"
        first = ctx.inputs.messages[0]
        if isinstance(first, dict) and first.get("role") == "system":
            base = str(first.get("content") or "")
            s_idx = base.find(start_tag)
            e_idx = base.rfind(end_tag)
            if s_idx >= 0 and e_idx > s_idx:
                after_end = e_idx + len(end_tag)
                base = (base[:s_idx].rstrip() + "\\n\\n" + base[after_end:].lstrip()).strip()
            first["content"] = f"{base}\\n\\n{block}" if base else block
        else:
            ctx.inputs.messages.insert(0, {"role": "system", "content": block})
'''
