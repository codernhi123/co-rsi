# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified diff-aware JavaScript CodeCheck entrypoint (openJiuwen JS style guide).

规则来源映射（openJiuwen-JavaScript-coding-style-guide.md）：
- JS.SYNTAX:    node --check 整文件语法校验（缺 Node 时显式报 JS_NODE_MISSING）
- JS.FMT.2.1:   规则 2.1 — 禁止 Tab 缩进（采用 2 空格缩进）
- JS.FMT.2.2:   规则 2.2 — 行宽不超过 120 字符（含 URL/命令的注释与纯字符串错误提示豁免）
- JS.FMT.2.5:   规则 2.5 — 条件与循环语句不得写成单行
- JS.FMT.2.8:   规则 2.8 — 多个变量定义或多次赋值语句不得写在同一行（for 循环头例外）
- JS.FMT.2.9:   规则 2.9 — 行尾禁止多余空格
- JS.CODE.3.1:  规则 3.1 — 禁止使用 var，优先 const，需重赋值用 let
- JS.CODE.3.3:  规则 3.3 — 禁止封装基本类型（new Boolean/Number/String）
- JS.CODE.3.4:  规则 3.4 — 禁止使用 with
- JS.CODE.3.6:  规则 3.6 — 禁止 IE 条件注释（/*@cc_on、/*@if、/*@set）
- JS.CODE.3.7:  规则 3.7 — 禁止修改内置对象原型
- JS.CODE.3.8:  规则 3.8 — 禁止实例直接调用 Object.prototype 内置方法
- JS.CODE.3.9:  规则 3.9 — 禁止使用 __proto__
- JS.CODE.3.10: 规则 3.10 — 禁止使用 new Function(...) 及 eval(...)
- JS.CODE.3.15: 建议 3.15 — 禁止使用 new Array(...) / new Object()
- FE_ASSET_MISSING:   corsi/lab/static/index.html 引用的本地静态资源必须存在
- FE_DEPLOY_MANIFEST: index.html 引用的本地静态资源必须登记于 plugins/rsi-lab/deploy.py REQUIRED_FILES
- FE_BUNDLE_STALE:    corsi/lab/frontend/build.mjs --check 产物必须与源码保持一致
- BIOME.<category>:   biome check --reporter=json 诊断（排除自动生成的 bundle）
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

RULE_SOURCES = {
    "JS.SYNTAX": "node:--check",
    "JS.FMT.2.1": "openJiuwen:2.1(no-tabs)",
    "JS.FMT.2.2": "openJiuwen:2.2(max-len-120)",
    "JS.FMT.2.5": "openJiuwen:2.5(no-single-line-control)",
    "JS.FMT.2.8": "openJiuwen:2.8(no-multi-var-or-assign-line)",
    "JS.FMT.2.9": "openJiuwen:2.9(no-trailing-whitespace)",
    "JS.CODE.3.1": "openJiuwen:3.1(no-var)",
    "JS.CODE.3.3": "openJiuwen:3.3(no-new-wrappers)",
    "JS.CODE.3.4": "openJiuwen:3.4(no-with)",
    "JS.CODE.3.6": "openJiuwen:3.6(no-ie-conditional-comment)",
    "JS.CODE.3.7": "openJiuwen:3.7(no-extend-native)",
    "JS.CODE.3.8": "openJiuwen:3.8(no-prototype-builtins)",
    "JS.CODE.3.9": "openJiuwen:3.9(no-proto)",
    "JS.CODE.3.10": "openJiuwen:3.10(no-eval-and-new-function)",
    "JS.CODE.3.15": "openJiuwen:3.15(no-new-array-or-object)",
    "FE_ASSET_MISSING": "rsi-lab:static-asset-exists",
    "FE_DEPLOY_MANIFEST": "rsi-lab:deploy-required-files",
    "FE_BUNDLE_STALE": "rsi-lab:frontend-bundle-freshness",
    "JS_BIOME_MISSING": "biome:binary-available",
}

JS_SUFFIXES = frozenset({".js", ".cjs", ".mjs"})
BIOME_SUFFIXES = frozenset({".js", ".cjs", ".mjs", ".css"})
GENERATED_BUNDLES = frozenset(
    {
        "corsi/lab/static/app.js",
        "corsi/lab/static/model-settings.js",
    }
)
BUNDLE_BUILD_REL = "corsi/lab/frontend/build.mjs"
BUNDLE_TRIGGER_PREFIX = "corsi/lab/frontend/"
BIOME_SCOPE_PREFIXES = (
    "corsi/lab/frontend/",
    "corsi/lab/static/",
    "plugins/rsi-lab/",
    "tests/frontend/",
    "tests/plugins/rsi_lab/",
)
PROD_ROOTS = ("corsi", "plugins", "examples")
TEST_ROOTS = ("tests",)
MAX_LINE_LENGTH = 120
ASSET_TRIGGER_FILES = frozenset({"corsi/lab/static/index.html", "plugins/rsi-lab/deploy.py"})

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DISABLE_RE = re.compile(r"//\s*js-lint-disable-(line|next-line)\s+([A-Za-z0-9_.,\s-]+)")
_URL_RE = re.compile(r"https?://\S+")
_ERROR_STRING_RE = re.compile(
    r"""^\s*(?:throw\s+new\s+\w*Error|return\s+|console\.\w+|assert\.\w+)?.*(['"`])[^'"`]{40,}\1""",
)
_IE_CONDITIONAL_RE = re.compile(r"/\*\s*@(?:cc_on|if|set)\b")
_VAR_RE = re.compile(r"(?<![.\w$])var\s+")
_WRAPPER_RE = re.compile(r"\bnew\s+(?:Boolean|Number|String)\s*\(")
_WITH_RE = re.compile(r"(?<![.\w$])with\s*\(")
_EXTEND_NATIVE_RE = re.compile(
    r"\b(?:Array|Object|String|Number|Boolean|Function|Date|RegExp|Promise|Map|Set)"
    r"\.prototype(?:\.[A-Za-z_$][A-Za-z0-9_$]*|\s*\[[^\]]+\])\s*=(?!=)",
)
_PROTO_BUILTIN_RE = re.compile(r"\.(hasOwnProperty|isPrototypeOf|propertyIsEnumerable)\s*\(")
_SAFE_PROTO_CALL_RE = re.compile(
    r"(?:Object\.prototype|\{\})\.(?:hasOwnProperty|isPrototypeOf|propertyIsEnumerable)\.call\s*\(",
)
_PROTO_PROP_RE = re.compile(r"\.__proto__\b")
_PROTO_BRACKET_RE = re.compile(r"""\[\s*(['"])__proto__\1\s*\]""")
_NEW_FUNCTION_RE = re.compile(r"\bnew\s+Function\s*\(")
_EVAL_RE = re.compile(r"(?<![.\w$])eval\s*\(")
_NEW_CONTAINER_RE = re.compile(r"\bnew\s+(?:Array|Object)\s*\(")
_CONTROL_START_RE = re.compile(r"^\s*(?:if|for|while)\s*\(")
_DECL_START_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let)\s+")
_SINGLE_ASSIGN_RE = re.compile(r"(?<![=!<>])=(?![=>])")
_REGEX_PREV_KEYWORDS = frozenset(
    {"return", "throw", "case", "in", "of", "typeof", "void", "delete", "new", "yield", "await", "else", "do"},
)
_REGEX_PREV_CHARS = frozenset("=(,[!&|?:;~+-*/%^<>{}")


def _git_executable() -> str:
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git executable not found")
    return str(Path(executable).absolute())


def find_node() -> str | None:
    """Locate Node.js executable, honoring CORSI_NODE_BIN override for tests."""
    override = os.environ.get("CORSI_NODE_BIN", "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
        return None
    found = shutil.which("node")
    return str(Path(found).absolute()) if found else None


def find_biome(root: Path | None = None) -> str | None:
    """Locate Biome executable, honoring CORSI_BIOME_BIN override ('off' disables)."""
    override = os.environ.get("CORSI_BIOME_BIN", "").strip()
    if override == "off":
        return None
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
        return None
    base_root = root if root is not None else Path.cwd()
    local_bin = base_root / "node_modules" / ".bin" / "biome"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin.absolute())
    found = shutil.which("biome")
    return str(Path(found).absolute()) if found else None


def _is_biome_target_rel(root: Path, rel: Path) -> bool:
    if rel.is_absolute() or ".." in rel.parts or _is_ignored_part(rel.parts):
        return False
    if rel.suffix.lower() not in BIOME_SUFFIXES:
        return False
    rel_posix = rel.as_posix()
    if rel_posix in GENERATED_BUNDLES:
        return False
    suffix = rel.suffix.lower()
    if suffix == ".css":
        if not rel_posix.startswith("corsi/lab/static/"):
            return False
    elif rel_posix.startswith("corsi/lab/static/"):
        is_root_static_js = len(rel.parts) == 4
        is_game_js = rel_posix.startswith("corsi/lab/static/games/")
        if not (is_root_static_js or is_game_js):
            return False
    elif not any(rel_posix.startswith(prefix) for prefix in BIOME_SCOPE_PREFIXES):
        return False
    full = root / rel
    if not full.is_file() or full.is_symlink():
        return False
    return full.resolve().is_relative_to(root.resolve())


def _normalize_biome_files(root: Path, files: list[Path]) -> list[Path]:
    resolved_root = root.resolve()
    normalized: set[Path] = set()
    for item in files:
        if item.is_absolute():
            resolved = item.resolve()
            if not resolved.is_relative_to(resolved_root):
                continue
            rel = resolved.relative_to(resolved_root)
        else:
            rel = item
        if _is_biome_target_rel(resolved_root, rel):
            normalized.add(rel)
    return sorted(normalized)


def _is_ignored_part(parts: tuple[str, ...]) -> bool:
    return any(part in {"node_modules", ".git", ".venv", "__pycache__"} for part in parts)


def _is_valid_js_rel(root: Path, rel: Path) -> bool:
    if rel.is_absolute() or ".." in rel.parts or _is_ignored_part(rel.parts):
        return False
    if rel.suffix.lower() not in JS_SUFFIXES:
        return False
    full = root / rel
    if not full.is_file() or full.is_symlink():
        return False
    return full.resolve().is_relative_to(root.resolve())


def _normalize_files(root: Path, files: list[Path]) -> list[Path]:
    resolved_root = root.resolve()
    normalized: set[Path] = set()
    for item in files:
        if item.is_absolute():
            resolved = item.resolve()
            if not resolved.is_relative_to(resolved_root):
                continue
            rel = resolved.relative_to(resolved_root)
        else:
            rel = item
        if _is_valid_js_rel(resolved_root, rel):
            normalized.add(rel)
    return sorted(normalized)


def _git_lines(root: Path, args: list[str]) -> list[str]:
    result = subprocess.run(
        [_git_executable(), *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.split("\0") if line]


def discover_changed_js_files(root: Path, *, base: str = "HEAD") -> list[Path]:
    """Discover changed or untracked JS/CJS/MJS files relative to git base."""
    tracked = _git_lines(root, ["diff", "--name-only", "-z", "--diff-filter=ACMR", base, "--"])
    untracked = _git_lines(root, ["ls-files", "-z", "--others", "--exclude-standard"])
    candidates = [Path(item) for item in sorted({*tracked, *untracked})]
    return _normalize_files(root, candidates)


def changed_lines(root: Path, rel: Path, *, base: str = "HEAD") -> set[int] | None:
    """Return added/modified 1-based line numbers, or None for untracked/new files."""
    rel_posix = rel.as_posix()
    ls_result = subprocess.run(
        [_git_executable(), "ls-files", "--error-unmatch", "--", rel_posix],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if ls_result.returncode != 0:
        return None
    diff_result = subprocess.run(
        [_git_executable(), "diff", "-U0", "--no-color", base, "--", rel_posix],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_result.returncode != 0:
        return None
    lines: set[int] = set()
    for raw_line in diff_result.stdout.splitlines():
        match = _HUNK_RE.match(raw_line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count == 0:
            continue
        lines.update(range(start, start + count))
    return lines


def _last_code_token(text: str, index: int) -> str:
    pos = index - 1
    while pos >= 0 and text[pos].isspace():
        pos -= 1
    if pos < 0:
        return ""
    if text[pos].isalnum() or text[pos] in "_$":
        end = pos + 1
        while pos >= 0 and (text[pos].isalnum() or text[pos] in "_$"):
            pos -= 1
        return text[pos + 1:end]
    return text[pos]


def _can_start_regex(text: str, index: int) -> bool:
    prev = _last_code_token(text, index)
    if not prev:
        return True
    if prev in _REGEX_PREV_KEYWORDS:
        return True
    return len(prev) == 1 and prev in _REGEX_PREV_CHARS


def _consume_quoted(text: str, pos: int, out: list[str], quote: str) -> int:
    length = len(text)
    out.append(quote)
    pos += 1
    while pos < length:
        ch = text[pos]
        if ch == "\\" and pos + 1 < length:
            nxt = text[pos + 1]
            out.append(" " if nxt != "\n" else "\n")
            out.append(" " if nxt != "\n" else "\n")
            pos += 2
            continue
        if ch == quote:
            out.append(quote)
            return pos + 1
        out.append("\n" if ch == "\n" else " ")
        pos += 1
    return pos


def _consume_line_comment(text: str, pos: int, out: list[str]) -> int:
    length = len(text)
    while pos < length and text[pos] != "\n":
        out.append(" ")
        pos += 1
    return pos


def _consume_block_comment(text: str, pos: int, out: list[str]) -> int:
    length = len(text)
    out.append(" ")
    out.append(" ")
    pos += 2
    while pos < length:
        ch = text[pos]
        if ch == "*" and pos + 1 < length and text[pos + 1] == "/":
            out.append(" ")
            out.append(" ")
            return pos + 2
        out.append("\n" if ch == "\n" else " ")
        pos += 1
    return pos


def _consume_regex(text: str, pos: int, out: list[str]) -> int:
    length = len(text)
    in_class = False
    out.append("/")
    pos += 1
    while pos < length:
        ch = text[pos]
        if ch == "\\" and pos + 1 < length:
            nxt = text[pos + 1]
            out.append(" ")
            out.append("\n" if nxt == "\n" else " ")
            pos += 2
            continue
        if ch == "\n":
            out.append("\n")
            return pos + 1
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            out.append("/")
            return pos + 1
        out.append(" ")
        pos += 1
    return pos


def _mask_js_non_code(text: str, *, preserve_strings: bool = False) -> str:
    """Replace comments, string contents, and regex literals with spaces while keeping line breaks."""
    length = len(text)
    out: list[str] = []
    pos = 0
    # Stack tracks template interpolation brace depth so `${...}` remains visible as code.
    template_depths: list[int] = []
    in_template = False

    while pos < length:
        ch = text[pos]
        if in_template:
            if ch == "\\" and pos + 1 < length:
                nxt = text[pos + 1]
                out.append(ch if preserve_strings else " ")
                out.append(nxt if (preserve_strings or nxt == "\n") else " ")
                pos += 2
                continue
            if ch == "`":
                out.append("`")
                in_template = False
                pos += 1
                continue
            if ch == "$" and pos + 1 < length and text[pos + 1] == "{":
                out.append("$")
                out.append("{")
                template_depths.append(1)
                in_template = False
                pos += 2
                continue
            out.append(ch if (preserve_strings or ch == "\n") else " ")
            pos += 1
            continue

        if ch == "/" and pos + 1 < length:
            nxt = text[pos + 1]
            if nxt == "/":
                pos = _consume_line_comment(text, pos, out)
                continue
            if nxt == "*":
                pos = _consume_block_comment(text, pos, out)
                continue
            if _can_start_regex(text, pos):
                pos = _consume_regex(text, pos, out)
                continue

        if ch in ("'", '"'):
            if preserve_strings:
                end_pos = _consume_quoted_raw(text, pos, out, ch)
                pos = end_pos
            else:
                pos = _consume_quoted(text, pos, out, ch)
            continue

        if ch == "`":
            out.append("`")
            in_template = True
            pos += 1
            continue

        if template_depths:
            if ch == "{":
                template_depths[-1] += 1
            elif ch == "}":
                template_depths[-1] -= 1
                if template_depths[-1] == 0:
                    template_depths.pop()
                    out.append("}")
                    in_template = True
                    pos += 1
                    continue

        out.append(ch)
        pos += 1
    return "".join(out)


def _consume_quoted_raw(text: str, pos: int, out: list[str], quote: str) -> int:
    length = len(text)
    out.append(quote)
    pos += 1
    while pos < length:
        ch = text[pos]
        if ch == "\\" and pos + 1 < length:
            out.append(ch)
            out.append(text[pos + 1])
            pos += 2
            continue
        out.append(ch)
        pos += 1
        if ch == quote:
            return pos
    return pos


def _parse_disabled_rules(line: str) -> tuple[str | None, set[str]]:
    match = _DISABLE_RE.search(line)
    if not match:
        return None, set()
    scope = match.group(1)
    tokens = {tok.strip() for tok in re.split(r"[,\s]+", match.group(2)) if tok.strip()}
    return scope, tokens


def _collect_suppressions(raw_lines: list[str]) -> dict[int, set[str]]:
    suppressed: dict[int, set[str]] = {}
    for lineno, line in enumerate(raw_lines, 1):
        scope, tokens = _parse_disabled_rules(line)
        if not scope or not tokens:
            continue
        target = lineno if scope == "line" else lineno + 1
        suppressed.setdefault(target, set()).update(tokens)
    return suppressed


def _is_suppressed(suppressed: dict[int, set[str]], lineno: int, rule_id: str) -> bool:
    tokens = suppressed.get(lineno)
    if not tokens:
        return False
    return "all" in tokens or rule_id in tokens


def _is_exempt_long_line(raw_line: str) -> bool:
    stripped = raw_line.lstrip()
    has_url = bool(_URL_RE.search(raw_line))
    if has_url and stripped.startswith(("//", "/*", "*")):
        return True
    if has_url and any(quote in raw_line for quote in ("'", '"', "`")):
        return True
    return bool(_ERROR_STRING_RE.match(raw_line))


def _find_matching_paren(line: str, open_index: int) -> int | None:
    depth = 0
    for idx in range(open_index, len(line)):
        ch = line[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _is_single_line_control(masked_line: str) -> bool:
    match = _CONTROL_START_RE.match(masked_line)
    if not match:
        return False
    open_paren = masked_line.find("(", match.start())
    if open_paren < 0:
        return False
    close_paren = _find_matching_paren(masked_line, open_paren)
    if close_paren is None:
        return False
    rest = masked_line[close_paren + 1:].strip()
    if not rest:
        return False
    if not rest.startswith("{"):
        return True
    if rest == "{":
        return False
    # Single-line `{ ... }` is disallowed when it holds non-empty code or trailing `else`.
    if rest.startswith("{}"):
        return False
    inner_end = rest.find("}")
    if inner_end < 0:
        return False
    inner = rest[1:inner_end].strip()
    return bool(inner) or "else" in rest[inner_end + 1:]


def _strip_nested_segments(line: str) -> str:
    """Blank out characters inside (), [], and {} so only top-level separators remain."""
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    out: list[str] = []
    for ch in line:
        if ch == "(":
            depth_paren += 1
            out.append(" ")
            continue
        if ch == ")":
            depth_paren = max(0, depth_paren - 1)
            out.append(" ")
            continue
        if ch == "[":
            depth_bracket += 1
            out.append(" ")
            continue
        if ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
            out.append(" ")
            continue
        if ch == "{":
            depth_brace += 1
            out.append(" ")
            continue
        if ch == "}":
            depth_brace = max(0, depth_brace - 1)
            out.append(" ")
            continue
        in_nested = depth_paren > 0 or depth_bracket > 0 or depth_brace > 0
        out.append(" " if in_nested else ch)
    return "".join(out)


def _is_multi_var_or_assign(masked_line: str) -> bool:
    stripped = masked_line.strip()
    if not stripped or stripped.startswith("for"):
        return False
    top_level = _strip_nested_segments(stripped)
    if _DECL_START_RE.match(top_level) and "," in top_level:
        return True
    parts = [part.strip() for part in top_level.split(";") if part.strip()]
    if len(parts) < 2:
        return False
    assign_count = sum(1 for part in parts if _SINGLE_ASSIGN_RE.search(part))
    return assign_count >= 2


def _has_unsafe_proto_builtin(masked_line: str) -> bool:
    for match in _PROTO_BUILTIN_RE.finditer(masked_line):
        prefix = masked_line[:match.start()]
        if prefix.endswith(("Object.prototype", "{}")):
            continue
        if _SAFE_PROTO_CALL_RE.search(masked_line[max(0, match.start() - 20):match.end() + 6]):
            continue
        return True
    return False


def _is_prod_js(rel: Path) -> bool:
    return bool(rel.parts) and rel.parts[0] in PROD_ROOTS


def _check_raw_line(
    raw_line: str,
    *,
    is_prod: bool,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if "\t" in raw_line[:len(raw_line) - len(raw_line.lstrip(" \t"))]:
        found.append(("JS.FMT.2.1", "禁止使用 Tab 缩进，请使用 2 个空格"))
    if _IE_CONDITIONAL_RE.search(raw_line):
        found.append(("JS.CODE.3.6", "禁止使用 IE 条件注释"))
    if is_prod:
        if raw_line.endswith((" ", "\t")):
            found.append(("JS.FMT.2.9", "行尾禁止多余空格"))
        if len(raw_line) > MAX_LINE_LENGTH and not _is_exempt_long_line(raw_line):
            found.append(("JS.FMT.2.2", f"行宽超过 {MAX_LINE_LENGTH} 字符（当前 {len(raw_line)}）"))
    return found


def _check_code_line(
    masked_line: str,
    no_comment_line: str,
    *,
    is_prod: bool,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if _VAR_RE.search(masked_line):
        found.append(("JS.CODE.3.1", "禁止使用 var，请改用 const 或 let"))
    if _WRAPPER_RE.search(masked_line):
        found.append(("JS.CODE.3.3", "禁止封装基本类型（new Boolean/Number/String）"))
    if _WITH_RE.search(masked_line):
        found.append(("JS.CODE.3.4", "禁止使用 with"))
    if _EXTEND_NATIVE_RE.search(masked_line):
        found.append(("JS.CODE.3.7", "禁止修改内置对象原型"))
    if _has_unsafe_proto_builtin(masked_line):
        found.append(("JS.CODE.3.8", "禁止直接调用 Object.prototype 方法，请使用 Object.prototype.<fn>.call"))
    if _PROTO_PROP_RE.search(masked_line) or _PROTO_BRACKET_RE.search(no_comment_line):
        found.append(("JS.CODE.3.9", "禁止使用 __proto__，请改用 Object.getPrototypeOf"))
    if _NEW_FUNCTION_RE.search(masked_line) or _EVAL_RE.search(masked_line):
        found.append(("JS.CODE.3.10", "禁止使用 eval 或 new Function"))
    if _NEW_CONTAINER_RE.search(masked_line):
        found.append(("JS.CODE.3.15", "建议使用字面量 [] / {} 替代 new Array / new Object"))
    if is_prod:
        if _is_single_line_control(masked_line):
            found.append(("JS.FMT.2.5", "条件或循环语句不得写在同一行"))
        if _is_multi_var_or_assign(masked_line):
            found.append(("JS.FMT.2.8", "多个变量定义或多次赋值不得写在同一行"))
    return found


def check_js_file(
    root: Path,
    rel: Path,
    *,
    diff_only: bool = True,
    base: str = "HEAD",
) -> list[str]:
    """Run static openJiuwen JS style rules on a single file (skips generated bundles)."""
    if rel.as_posix() in GENERATED_BUNDLES:
        return []
    full = root / rel
    if not full.is_file():
        return []
    text = full.read_text(encoding="utf-8", errors="replace")
    raw_lines = text.splitlines()
    masked_lines = _mask_js_non_code(text).splitlines()
    no_comment_lines = _mask_js_non_code(text, preserve_strings=True).splitlines()
    suppressed = _collect_suppressions(raw_lines)
    active_lines = changed_lines(root, rel, base=base) if diff_only else None
    is_prod = _is_prod_js(rel)
    rel_posix = rel.as_posix()
    issues: list[str] = []

    for lineno, raw_line in enumerate(raw_lines, 1):
        if active_lines is not None and lineno not in active_lines:
            continue
        masked_line = masked_lines[lineno - 1] if lineno - 1 < len(masked_lines) else ""
        no_comment_line = no_comment_lines[lineno - 1] if lineno - 1 < len(no_comment_lines) else ""
        candidates = _check_raw_line(raw_line, is_prod=is_prod)
        candidates.extend(_check_code_line(masked_line, no_comment_line, is_prod=is_prod))
        for rule_id, message in candidates:
            if _is_suppressed(suppressed, lineno, rule_id):
                continue
            issues.append(f"{rel_posix}:{lineno}: {rule_id} {message}")
    return issues


def node_syntax_diagnostics(
    root: Path,
    files: list[Path],
    *,
    node: str | None = None,
) -> list[str]:
    """Run `node --check` on each target JS file; report JS_NODE_MISSING when node is absent."""
    if not files:
        return []
    executable = node if node is not None else find_node()
    if not executable:
        return [
            "JS_NODE_MISSING 未检测到 node，无法执行 JS 语法校验（node --check）；"
            "请安装 Node.js 或设置 CORSI_NODE_BIN"
        ]
    issues: list[str] = []
    for rel in files:
        result = subprocess.run(
            [executable, "--check", str(root / rel)],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail_lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
            detail = detail_lines[0] if detail_lines else f"exit={result.returncode}"
            issues.append(f"{rel.as_posix()}: JS.SYNTAX {detail}")
    return issues


class _LocalAssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.assets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name.lower(): (value or "") for name, value in attrs}
        raw_url = ""
        if tag == "script":
            raw_url = attr_map.get("src", "")
        elif tag == "link":
            raw_url = attr_map.get("href", "")
        if not raw_url:
            return
        parsed = urlsplit(raw_url)
        if parsed.scheme or parsed.netloc:
            return
        path_text = parsed.path.lstrip("/")
        if path_text.startswith("./"):
            path_text = path_text[2:]
        if path_text:
            self.assets.append(path_text)


def _extract_required_files(deploy_path: Path) -> set[str]:
    if not deploy_path.is_file():
        return set()
    try:
        tree = ast.parse(deploy_path.read_text(encoding="utf-8"), filename=str(deploy_path))
    except SyntaxError:
        return set()
    required: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "REQUIRED_FILES" for target in node.targets):
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            for elt in node.value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    required.add(elt.value)
    return required


def frontend_asset_diagnostics(root: Path) -> list[str]:
    """Verify RSI Lab index.html local asset references exist and match deploy.py REQUIRED_FILES."""
    index_path = root / "corsi/lab/static/index.html"
    static_dir = root / "corsi/lab/static"
    deploy_path = root / "plugins/rsi-lab/deploy.py"
    if not index_path.is_file():
        return []
    parser = _LocalAssetParser()
    parser.feed(index_path.read_text(encoding="utf-8"))
    required_files = _extract_required_files(deploy_path)
    issues: list[str] = []
    seen: set[str] = set()
    for asset in parser.assets:
        if asset in seen:
            continue
        seen.add(asset)
        if asset == "host-bridge.js":
            standalone = static_dir / "standalone-bridge.js"
            plugin_bridge = root / "plugins/rsi-lab/frontend/dist/host-bridge.js"
            if not standalone.is_file():
                issues.append(
                    "corsi/lab/static/index.html: FE_ASSET_MISSING "
                    "缺少 standalone-bridge.js（host-bridge.js 运行时映射）"
                )
            if not plugin_bridge.is_file():
                issues.append(
                    "corsi/lab/static/index.html: FE_ASSET_MISSING 缺少 plugins/rsi-lab/frontend/dist/host-bridge.js"
                )
        elif not (static_dir / asset).is_file():
            issues.append(f"corsi/lab/static/index.html: FE_ASSET_MISSING 引用的本地资源不存在：{asset}")
        manifest_entry = f"frontend/dist/{asset}"
        if deploy_path.is_file() and manifest_entry not in required_files:
            issues.append(
                f"plugins/rsi-lab/deploy.py: FE_DEPLOY_MANIFEST REQUIRED_FILES 缺少 index.html 引用的资源："
                f"{manifest_entry}"
            )
    return issues


def needs_bundle_check(paths: set[str] | list[Path]) -> bool:
    """Return True when any path affects generated RSI Lab frontend bundles."""
    for item in paths:
        rel_posix = item.as_posix() if isinstance(item, Path) else item
        if rel_posix in GENERATED_BUNDLES or rel_posix.startswith(BUNDLE_TRIGGER_PREFIX):
            return True
    return False


_needs_bundle_check = needs_bundle_check


def bundle_freshness_diagnostics(root: Path, *, node: str | None = None) -> list[str]:
    """Verify bundled RSI Lab assets match corsi/lab/frontend/src via build.mjs --check."""
    build_script = root / BUNDLE_BUILD_REL
    if not build_script.is_file():
        return []
    executable = node if node is not None else find_node()
    if not executable:
        return [
            "JS_NODE_MISSING 未检测到 node，无法执行前端 bundle 一致性校验（build.mjs --check）；"
            "请安装 Node.js 或设置 CORSI_NODE_BIN"
        ]
    result = subprocess.run(
        [executable, str(build_script), "--check"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return []
    output_lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
    if not output_lines:
        return [f"{BUNDLE_BUILD_REL}: FE_BUNDLE_STALE 前端 bundle 与源码不一致，请运行 npm run build"]
    issues: list[str] = []
    for line in output_lines:
        if "FE_BUNDLE_STALE" in line:
            issues.append(f"{BUNDLE_BUILD_REL}: {line}")
        else:
            issues.append(f"{BUNDLE_BUILD_REL}: FE_BUNDLE_STALE {line}")
    return issues


def _extract_biome_json(stdout: str) -> dict | None:
    start = stdout.find("{")
    end = stdout.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(stdout[start:end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _format_biome_diagnostic(diag: dict) -> str:
    category = str(diag.get("category") or "unknown")
    message = str(diag.get("message") or "").strip().splitlines()[0] if diag.get("message") else category
    location = diag.get("location") if isinstance(diag.get("location"), dict) else {}
    raw_path = location.get("path")
    if isinstance(raw_path, dict):
        path_text = str(raw_path.get("file") or raw_path.get("path") or "<unknown>")
    else:
        path_text = str(raw_path or "<unknown>")
    start_pos = location.get("start") if isinstance(location.get("start"), dict) else {}
    line = start_pos.get("line")
    if isinstance(line, int) and line > 0:
        return f"{path_text}:{line}: BIOME.{category} {message}"
    return f"{path_text}: BIOME.{category} {message}"


def run_biome_check(
    root: Path,
    files: list[Path],
    *,
    biome: str | None = None,
) -> list[str]:
    """Run Biome check (--reporter=json) on scoped frontend files excluding generated bundles."""
    biome_override = os.environ.get("CORSI_BIOME_BIN", "").strip()
    if biome is None and biome_override == "off":
        return []
    if not (root / "biome.json").is_file():
        return []
    targets = _normalize_biome_files(root, files)
    if not targets:
        return []
    executable = biome if biome is not None else find_biome(root)
    if not executable:
        if (root / "biome.json").is_file() and biome_override != "off":
            return ["JS_BIOME_MISSING 未检测到 biome，请运行 npm install（或设置 CORSI_BIOME_BIN）"]
        return []
    result = subprocess.run(
        [
            executable,
            "check",
            "--diagnostic-level=error",
            "--reporter=json",
            "--no-errors-on-unmatched",
            *[p.as_posix() for p in targets],
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    payload = _extract_biome_json(result.stdout or "")
    if payload is None:
        if result.returncode == 0:
            return []
        detail_lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
        detail = detail_lines[0] if detail_lines else f"exit={result.returncode}"
        return [f"biome.json: BIOME.error {detail}"]
    diagnostics = payload.get("diagnostics")
    if not isinstance(diagnostics, list):
        return []
    return [_format_biome_diagnostic(item) for item in diagnostics if isinstance(item, dict)]


def run_all_checks(
    root: Path,
    files: list[Path],
    *,
    diff_only: bool = True,
    base: str = "HEAD",
    include_node: bool = True,
    include_assets: bool = True,
    include_bundle: bool = False,
    include_biome: bool = False,
    biome_files: list[Path] | None = None,
) -> list[str]:
    """Run static JS rules, optional node --check, bundle freshness, Biome, and asset checks."""
    valid_files = _normalize_files(root, files)
    issues: list[str] = []
    biome_targets = biome_files if biome_files is not None else valid_files
    biome_enabled = (
        include_biome
        and (root / "biome.json").is_file()
        and os.environ.get("CORSI_BIOME_BIN", "").strip() != "off"
        and find_biome(root) is not None
    )
    biome_covered = set(_normalize_biome_files(root, biome_targets)) if biome_enabled else set()
    for rel in valid_files:
        file_issues = check_js_file(root, rel, diff_only=diff_only, base=base)
        if rel in biome_covered:
            # Biome owns formatting for files it actually checks; keep JS.CODE.* / JS.SYNTAX / asset / bundle gates.
            file_issues = [item for item in file_issues if " JS.FMT." not in item]
        issues.extend(file_issues)
    if include_node and valid_files:
        issues.extend(node_syntax_diagnostics(root, valid_files))
    if include_bundle:
        issues.extend(bundle_freshness_diagnostics(root))
    if include_biome:
        issues.extend(run_biome_check(root, biome_targets))
    if include_assets:
        issues.extend(frontend_asset_diagnostics(root))
    return issues


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for diff-aware JavaScript CodeCheck."""
    parser = argparse.ArgumentParser(description="Check JS/CJS/MJS files against openJiuwen JS style rules.")
    parser.add_argument("--changed-lines", action="store_true", help="Restrict static rules to changed lines.")
    parser.add_argument("--all-lines", action="store_true", help="Check all lines in target files.")
    parser.add_argument("--no-node-check", action="store_true", help="Skip `node --check` syntax verification.")
    parser.add_argument("--skip-assets", action="store_true", help="Skip index.html / deploy.py asset consistency.")
    parser.add_argument("--skip-biome", action="store_true", help="Skip Biome check on scoped frontend files.")
    parser.add_argument("--base", default="HEAD", help="Base git ref used for diff discovery and line filtering.")
    parser.add_argument("files", nargs="*", help="JS files relative to repository root (defaults to git diff).")
    args = parser.parse_args(argv)

    root = Path.cwd().resolve()
    logging.basicConfig(stream=sys.stdout, format="%(message)s")
    if args.files:
        rels = [Path(item) for item in args.files]
        diff_only = args.changed_lines or (args.base != "HEAD" and not args.all_lines)
        include_assets = not args.skip_assets
        include_bundle = (not args.no_node_check) and (args.all_lines or _needs_bundle_check(rels))
        biome_files = rels
    else:
        try:
            rels = discover_changed_js_files(root, base=args.base)
        except FileNotFoundError as exc:
            logging.error("%s", exc)
            return 2
        diff_only = not args.all_lines
        changed_other = set(_git_lines(root, ["diff", "--name-only", "-z", "--diff-filter=ACMR", args.base, "--"]))
        changed_other.update(_git_lines(root, ["ls-files", "-z", "--others", "--exclude-standard"]))
        include_assets = (not args.skip_assets) and bool(ASSET_TRIGGER_FILES & changed_other)
        include_bundle = (not args.no_node_check) and (args.all_lines or _needs_bundle_check(changed_other))
        biome_files = [Path(item) for item in sorted(changed_other)]

    issues = run_all_checks(
        root,
        rels,
        diff_only=diff_only,
        base=args.base,
        include_node=not args.no_node_check,
        include_assets=include_assets,
        include_bundle=include_bundle,
        include_biome=not args.skip_biome,
        biome_files=biome_files,
    )
    if issues:
        for issue in issues:
            logging.error("%s", issue)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
