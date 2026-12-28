"""Unified diff-aware Python CodeCheck entrypoint (Ruff + Pylint whitelist + custom AST).

规则来源映射（G.* -> 检查引擎）：
- Ruff (pyproject.toml):
  G.FMT.02 -> E501, G.FMT.03 -> E302/E306, G.FMT.07 -> I, G.NAM.01(func/method) -> N802, G.NAM.04 -> A002,
  G.TES.01 -> S101, G.ERR.07 -> S110/S112, G.ERR.13 -> TRY203, G.CLS.11 -> SLF001, G.LOG.02 -> T201
- Ruff (diff-scoped in this module):
  G.CLS.07 -> PLR6301
- Pylint whitelist (diff-scoped non-test .py, dependency-group `codecheck`):
  G.FNM.01 -> W0102 (dangerous-default-value)
  G.VAR.03 -> W0621 (redefined-outer-name)
  G.EXP.05 -> W0640 (cell-var-from-loop)
  G.ERR.09 -> W0705 (duplicate-except)
  G.TYP.05 -> W0109 (duplicate-key)
  G.VAR.02 -> E0102 (function-redefined)
  G.CLS.04 -> W0231 (super-init-not-called)
  G.VAR.01 -> W0127 (self-assigning-variable)
- Custom AST (this module, Huawei-specific checks & Ruff blind-spot complements):
  G.OPR.04 -> forbid walrus :=
  G.SER.03 -> forbid yaml.load() / from yaml import load
  G.PSL.03 -> forbid sys.path.insert(0, ...) (diff-scoped)
  G.EXP.04 -> comprehension >2 clauses or multiline clause (diff-scoped)
  G.FMT.04 -> no space before slice colon
  G.FMT.07 -> pre-Py3.11 stdlib import placed after tomllib (diff-scoped)
  G.ERR.09 -> single-tuple except subclass overlap
  G.ERR.13 -> bare reraise without broader fallback except
  G.FNM.03 -> function positional arg count > limit (diff-scoped)
  G.TYP.07 -> local plain dict key access without .get()/KeyError guard (diff-scoped)
  G.TYP.08 -> type() comparison with int/float/bool & type(a) is type(b) exemptions (diff-scoped)
  G.NAM.01 -> module-level literal constant UPPER_CASE & function snake_case (diff-scoped)
  G.NAM.04 -> builtin-shadowing parameter name (diff-scoped; # noqa: A002 does not suppress)
  G.CLS.11 -> nested class non-self/cls private attribute access (diff-scoped)
  G.FIO.05 -> forbid '+' path/URL concatenation with separator (diff-scoped)
"""

from __future__ import annotations

import argparse
import ast
import builtins
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

RULE_SOURCES = {
    "G.FMT.02": "ruff:E501 + ast:type_ignore_line_length(diff)",
    "G.FMT.03": "ruff:E302,E306",
    "G.FMT.07": "ruff:I + ast:py311_stdlib_import_order(diff)",
    "G.FMT.08": "ast:single_line_def",
    "G.NAM.01": "ruff:N802 + ast:module_const,self_attr,func_name(diff)",
    "G.NAM.04": "ruff:A002 + ast:builtin_arg_name(diff)",
    "G.SER.03": "ast:yaml_load",
    "G.PSL.03": "ast:sys_path_insert_zero",
    "G.TES.01": "ruff:S101",
    "G.ERR.07": "ruff:S110,S112",
    "G.ERR.11": "ast:sys_exit_in_func(diff)",
    "G.ERR.13": "ruff:TRY203 + ast:bare_reraise",
    "G.CLS.11": "ruff:SLF001 + ast:nested_private_attr,upstream_noqa(diff)",
    "G.LOG.02": "ruff:T201,TID251",
    "G.CLS.07": "ruff:PLR6301(diff) + ast:stub_method(diff)",
    "G.FNM.01": "pylint:W0102",
    "G.FNM.03": "ast:too_many_args(diff)",
    "G.FNM.05": "ast:too_many_return_values(diff)",
    "G.FIO.01": "ast:os_open_mode(diff)",
    "G.VAR.03": "pylint:W0621 + ast:local_import_shadow(diff)",
    "G.EXP.05": "pylint:W0640",
    "G.ERR.09": "pylint:W0705 + ast:tuple_subclass",
    "G.TYP.05": "pylint:W0109",
    "G.TYP.07": "ast:local_dict_subscript(diff)",
    "G.VAR.02": "pylint:E0102",
    "G.CLS.04": "pylint:W0231",
    "G.VAR.01": "pylint:W0127",
    "G.OPR.04": "ast:walrus",
    "G.EXP.04": "ast:comprehension(diff)",
    "G.FMT.04": "ast:slice_colon_space",
    "G.TYP.08": "ast:type_check_with_exemptions(diff)",
    "G.FIO.05": "ast:path_sep_concat(diff)",
    "G.EXP.03": "ruff:E731 + ast:upstream_noqa(diff)",
    "T.PRM.01": "ast:test_loop_parametrize(diff)",
    "T.PRM.02": "ast:test_cartesian_parametrize(diff)",
    "T.PRM.03": "ast:test_large_parametrize(diff)",
}

PYLINT_RULE_MAP = {
    "W0102": ("dangerous-default-value", "G.FNM.01"),
    "W0621": ("redefined-outer-name", "G.VAR.03"),
    "W0640": ("cell-var-from-loop", "G.EXP.05"),
    "W0705": ("duplicate-except", "G.ERR.09"),
    "W0109": ("duplicate-key", "G.TYP.05"),
    "E0102": ("function-redefined", "G.VAR.02"),
    "W0231": ("super-init-not-called", "G.CLS.04"),
    "W0127": ("self-assigning-variable", "G.VAR.01"),
}
PYLINT_ENABLE_SYMBOLS = tuple(symbol for symbol, _ in PYLINT_RULE_MAP.values())

_BUILTIN_EXCEPTIONS = {
    name: obj
    for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, BaseException)
}
_DOTTED_STDLIB_EXCEPTIONS: dict[str, tuple[type[BaseException], ...]] = {}


def _load_dotted_exceptions() -> dict[str, tuple[type[BaseException], ...]]:
    import asyncio
    import json
    import re as _re
    import socket
    import ssl
    import subprocess as _subprocess
    import urllib.error

    return {
        "json.JSONDecodeError": (json.JSONDecodeError,),
        "asyncio.CancelledError": (asyncio.CancelledError,),
        "asyncio.TimeoutError": (asyncio.TimeoutError,),
        "socket.timeout": (socket.timeout,),
        "socket.error": (socket.error,),
        "ssl.SSLError": (ssl.SSLError,),
        "urllib.error.HTTPError": (urllib.error.HTTPError,),
        "urllib.error.URLError": (urllib.error.URLError,),
        "subprocess.TimeoutExpired": (_subprocess.TimeoutExpired,),
        "subprocess.CalledProcessError": (_subprocess.CalledProcessError,),
        "subprocess.SubprocessError": (_subprocess.SubprocessError,),
        "re.error": (_re.error,),
    }


_DOTTED_STDLIB_EXCEPTIONS = _load_dotted_exceptions()
_UPSTREAM_IGNORED_NOQA = re.compile(r"#\s*noqa:\s*[^#\n]*\b(SLF001|E731)\b", re.IGNORECASE)
_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore\b")
_MAX_LINE_LENGTH = 120
_MAX_RETURN_TUPLE = 5
_TYPE_COMPARE_OPS = (ast.Is, ast.IsNot, ast.Eq, ast.NotEq, ast.In, ast.NotIn)
_EXACT_NUMERIC_TYPES = frozenset({"int", "float"})
_BUILTIN_ARG_NAMES = frozenset(n for n in vars(builtins) if not (n.startswith("__") and n.endswith("__")))
_PY311_COMPAT_THIRD_PARTY = frozenset({"tomllib"})
_EXCLUDED_ROOTS = frozenset({"examples"})
_PRE_PY311_STDLIB = frozenset(sys.stdlib_module_names) - _PY311_COMPAT_THIRD_PARTY
_KEY_ERROR_GUARDS = frozenset({"KeyError", "LookupError", "Exception", "BaseException"})
_MAX_FUNCTION_ARGS = 10
_UPPER_CONST_RE = re.compile(r"^(_?[A-Z][A-Z0-9_]*|__[a-zA-Z0-9_]+__|_)$")
_SNAKE_FUNC_RE = re.compile(r"^(_*[a-z][a-z0-9_]*|__[a-zA-Z0-9_]+__|_)$")
_SCOPE_BOUNDARIES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_NOQA_RE = re.compile(r"#\s*noqa(?::\s*([A-Za-z0-9_.,\s-]+))?", re.IGNORECASE)
_CONCISE_RE = re.compile(r"^(.+?):(\d+):(\d+):\s*(.+)$")
_PYLINT_RE = re.compile(r"^(.+?):(\d+):(\d+):\s*([A-Z]\d{4})\s+\(([^)]+)\):\s*(.+)$")


def _git_executable() -> str:
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git executable not found")
    return str(Path(executable).absolute())


def find_ruff() -> str | None:
    """Locate the ruff binary inside the active Python environment or PATH."""
    executable = Path(sys.executable).with_name("ruff")
    if executable.is_file():
        return str(executable)
    return shutil.which("ruff")


def find_pylint() -> str | None:
    """Locate pylint binary, honoring CORSI_PYLINT_BIN override when set."""
    if "CORSI_PYLINT_BIN" in os.environ:
        override = os.environ["CORSI_PYLINT_BIN"].strip()
        return override or None
    executable = Path(sys.executable).with_name("pylint")
    if executable.is_file():
        return str(executable)
    return shutil.which("pylint")


def _parse_diff_lines(diff_stdout: str) -> set[int]:
    lines: set[int] = set()
    for line in diff_stdout.splitlines():
        match = _HUNK_RE.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count > 0:
            lines.update(range(start, start + count))
    return lines


def _diff_base_ref(root: Path, git_bin: str, base: str) -> str:
    if base == "HEAD":
        return "HEAD"
    merge_base = subprocess.run(
        [git_bin, "-C", str(root), "merge-base", base, "HEAD"],
        capture_output=True,
        text=True,
    )
    resolved = merge_base.stdout.strip()
    if merge_base.returncode == 0 and resolved:
        return resolved
    return base


def changed_lines(root: Path, rel: Path, *, base: str = "HEAD") -> set[int] | None:
    """Return 1-based added/modified line numbers vs base ref, or None to check the full file."""
    git_bin = _git_executable()
    rel_str = rel.as_posix()
    diff_base = _diff_base_ref(root, git_bin, base)
    if diff_base == "HEAD":
        status = subprocess.run(
            [git_bin, "-C", str(root), "status", "--porcelain=v1", "--", rel_str],
            capture_output=True,
            text=True,
        )
        if status.returncode != 0:
            return None
        status_line = status.stdout.splitlines()[0] if status.stdout.splitlines() else ""
        if not status_line or status_line[:2] in ("??", "A ", " A", "AM", "AD"):
            return None
    else:
        exists_in_base = subprocess.run(
            [git_bin, "-C", str(root), "cat-file", "-e", f"{diff_base}:{rel_str}"],
            capture_output=True,
            text=True,
        )
        if exists_in_base.returncode != 0:
            return None
    diff = subprocess.run(
        [git_bin, "-C", str(root), "diff", "-U0", diff_base, "--", rel_str],
        capture_output=True,
        text=True,
    )
    if diff.returncode != 0:
        return None
    return _parse_diff_lines(diff.stdout)


def _is_valid_python_rel(root: Path, rel: Path) -> bool:
    if rel.suffix != ".py":
        return False
    if rel.parts and rel.parts[0] in _EXCLUDED_ROOTS:
        return False
    full = root / rel
    return full.is_file() and not full.is_symlink()


def discover_changed_python_files(root: Path, *, base: str = "HEAD") -> list[Path]:
    """Discover added, copied, modified, or untracked .py files relative to base ref."""
    git_bin = _git_executable()
    verify = subprocess.run(
        [git_bin, "-C", str(root), "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if verify.returncode != 0:
        raise ValueError(f"无效的 Git 对比基线：{base}")

    diff_base = _diff_base_ref(root, git_bin, base)
    diff = subprocess.run(
        [git_bin, "-C", str(root), "diff", "--name-only", "-z", "--diff-filter=ACMR", diff_base, "--", "*.py"],
        capture_output=True,
    )
    if diff.returncode != 0:
        raise ValueError(f"无法读取相对 {base} 的 Git 变更：{diff.stderr.decode(errors='replace').strip()}")

    untracked = subprocess.run(
        [git_bin, "-C", str(root), "ls-files", "-z", "--others", "--exclude-standard", "--", "*.py"],
        capture_output=True,
    )
    if untracked.returncode != 0:
        raise ValueError(f"无法读取未跟踪文件：{untracked.stderr.decode(errors='replace').strip()}")

    candidates: set[Path] = set()
    for blob in (diff.stdout, untracked.stdout):
        for raw in blob.split(b"\0"):
            if not raw:
                continue
            rel = Path(os.fsdecode(raw))
            if _is_valid_python_rel(root, rel):
                candidates.add(rel)
    return sorted(candidates)


def _is_suppressed(source_lines: list[str], lineno: int, rule_ids: str | tuple[str, ...]) -> bool:
    if not (1 <= lineno <= len(source_lines)):
        return False
    match = _NOQA_RE.search(source_lines[lineno - 1])
    if not match:
        return False
    codes = match.group(1)
    if not codes:
        return True
    accepted = (rule_ids,) if isinstance(rule_ids, str) else rule_ids
    tokens = {tok.lower() for tok in re.split(r"[\s,]+", codes.strip()) if tok}
    return any(code.lower() in tokens for code in accepted)


def _line_intersects(node: ast.AST, lines: set[int] | None) -> bool:
    if lines is None:
        return True
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", start) or start
    return any(ln in lines for ln in range(start, end + 1))


def _is_single_arg_type_call(expr: ast.AST) -> bool:
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "type"
        and len(expr.args) == 1
        and not expr.keywords
    )


def _resolve_exception_classes(expr: ast.AST | None) -> list[tuple[str, type[BaseException]]]:
    if expr is None:
        return []
    elts = expr.elts if isinstance(expr, ast.Tuple) else [expr]
    resolved: list[tuple[str, type[BaseException]]] = []
    for elt in elts:
        if isinstance(elt, ast.Name) and elt.id in _BUILTIN_EXCEPTIONS:
            resolved.append((elt.id, _BUILTIN_EXCEPTIONS[elt.id]))
        elif isinstance(elt, ast.Attribute):
            dotted = ast.unparse(elt)
            if dotted in _DOTTED_STDLIB_EXCEPTIONS:
                for cls in _DOTTED_STDLIB_EXCEPTIONS[dotted]:
                    resolved.append((dotted, cls))
    return resolved


def _check_err_09(tree: ast.AST, rel_str: str, source_lines: list[str]) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler) or not isinstance(node.type, ast.Tuple):
            continue
        classes = _resolve_exception_classes(node.type)
        found_pair: tuple[str, str] | None = None
        for idx, (name_a, cls_a) in enumerate(classes):
            next_idx = idx + 1
            for name_b, cls_b in classes[next_idx:]:
                if cls_a is cls_b:
                    continue
                if issubclass(cls_a, cls_b):
                    found_pair = (name_a, name_b)
                    break
                if issubclass(cls_b, cls_a):
                    found_pair = (name_b, name_a)
                    break
            if found_pair is not None:
                break
        if found_pair is None or _is_suppressed(source_lines, node.lineno, "G.ERR.09"):
            continue
        child, parent = found_pair
        issues.append(
            f"{rel_str}:{node.lineno}: G.ERR.09 单个 except 禁止同时捕获父子异常（{child} 与 {parent} 重叠）"
        )
    return issues


def _is_exact_numeric_type(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Name) and expr.id in _EXACT_NUMERIC_TYPES:
        return True
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)) and expr.elts:
        return all(isinstance(elt, ast.Name) and elt.id in _EXACT_NUMERIC_TYPES for elt in expr.elts)
    return False


def _is_allowed_exact_type_check(node: ast.Compare) -> bool:
    if len(node.ops) != 1 or len(node.comparators) != 1:
        return False
    op = node.ops[0]
    left, right = node.left, node.comparators[0]
    if _is_single_arg_type_call(left) and _is_single_arg_type_call(right):
        return True
    if isinstance(op, (ast.Eq, ast.NotEq)):
        return False
    target = right if _is_single_arg_type_call(left) else left
    return _is_exact_numeric_type(target)


def _check_typ_08(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not _line_intersects(node, lines):
            continue
        if not any(isinstance(op, _TYPE_COMPARE_OPS) for op in node.ops):
            continue
        if not any(_is_single_arg_type_call(expr) for expr in (node.left, *node.comparators)):
            continue
        if _is_allowed_exact_type_check(node):
            continue
        if _is_suppressed(source_lines, node.lineno, "G.TYP.08"):
            continue
        issues.append(f"{rel_str}:{node.lineno}: G.TYP.08 请使用 isinstance() 替代 type() 进行类型判断")
    return issues


def _comprehension_violation_line(node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> int | None:
    clause_count = sum(1 + len(gen.ifs) for gen in node.generators)
    if clause_count > 2:
        return node.lineno
    for gen in node.generators:
        iter_end = getattr(gen.iter, "end_lineno", None)
        if iter_end is not None and iter_end > gen.target.lineno:
            return gen.target.lineno
        for cond in gen.ifs:
            cond_end = getattr(cond, "end_lineno", None)
            if cond_end is not None and cond_end > cond.lineno:
                return cond.lineno
    return None


def _check_exp_04(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    comp_types = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    for node in ast.walk(tree):
        if not isinstance(node, comp_types) or not _line_intersects(node, lines):
            continue
        flag_line = _comprehension_violation_line(node)
        if flag_line is None or _is_suppressed(source_lines, flag_line, "G.EXP.04"):
            continue
        issues.append(f"{rel_str}:{flag_line}: G.EXP.04 推导式或生成器表达式不应超过 2 个子句或包含跨行子句")
    return issues


def _check_opr_04(tree: ast.AST, rel_str: str, source_lines: list[str]) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.NamedExpr) or _is_suppressed(source_lines, node.lineno, "G.OPR.04"):
            continue
        issues.append(f"{rel_str}:{node.lineno}: G.OPR.04 禁止使用海象运算符 :=，请改用常规赋值语句")
    return issues


def _is_yaml_load_call(node: ast.Call, yaml_aliases: set[str], load_aliases: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in load_aliases
    if not isinstance(func, ast.Attribute) or func.attr != "load":
        return False
    return isinstance(func.value, ast.Name) and func.value.id in yaml_aliases


def _check_ser_03(tree: ast.AST, rel_str: str, source_lines: list[str]) -> list[str]:
    yaml_aliases: set[str] = set()
    load_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "yaml":
                    yaml_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "yaml":
            for alias in node.names:
                if alias.name == "load":
                    load_aliases.add(alias.asname or alias.name)
    if not yaml_aliases and not load_aliases:
        return []
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not _is_yaml_load_call(node, yaml_aliases, load_aliases):
            continue
        if _is_suppressed(source_lines, node.lineno, "G.SER.03"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.SER.03 禁止使用 yaml.load()，"
            "请改用 yaml.safe_load() 或 SafeLoader.get_single_data()"
        )
    return issues


def _is_sys_path_insert_zero(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "insert":
        return False
    target = func.value
    if not isinstance(target, ast.Attribute) or target.attr != "path":
        return False
    if not isinstance(target.value, ast.Name) or target.value.id != "sys":
        return False
    if not node.args or not isinstance(node.args[0], ast.Constant):
        return False
    first_arg = node.args[0].value
    return isinstance(first_arg, int) and not isinstance(first_arg, bool) and first_arg == 0


def _check_psl_03(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _line_intersects(node, lines):
            continue
        if not _is_sys_path_insert_zero(node) or _is_suppressed(source_lines, node.lineno, "G.PSL.03"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.PSL.03 修改 sys.path 时避免使用 insert(0, ...) "
            "以防模块重名覆盖，请改用 sys.path.append() 或标准包导入"
        )
    return issues


def _iter_function_args(args: ast.arguments) -> list[ast.arg]:
    all_args = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg is not None:
        all_args.append(args.vararg)
    if args.kwarg is not None:
        all_args.append(args.kwarg)
    return all_args


def _check_nam_04_args(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for arg in _iter_function_args(node.args):
            if arg.arg not in _BUILTIN_ARG_NAMES:
                continue
            if lines is not None and arg.lineno not in lines:
                continue
            if _is_suppressed(source_lines, arg.lineno, "G.NAM.04"):
                continue
            issues.append(
                f"{rel_str}:{arg.lineno}: G.NAM.04 参数名 '{arg.arg}' 重用了内置名"
                "（# noqa: A002 无法屏蔽上游 CodeCheck，请改名如 fmt/obj/kind）"
            )
    return issues


def _top_level_import_roots(stmt: ast.stmt) -> list[str]:
    if isinstance(stmt, ast.Import):
        return [alias.name.split(".", 1)[0] for alias in stmt.names]
    if not isinstance(stmt, ast.ImportFrom) or stmt.level != 0:
        return []
    if not stmt.module or stmt.module == "__future__":
        return []
    return [stmt.module.split(".", 1)[0]]


def _check_fmt_07_compat(
    tree: ast.Module,
    rel_str: str,
    source_lines: list[str],
    lines: set[int] | None,
) -> list[str]:
    issues: list[str] = []
    seen_compat_mod: str | None = None
    seen_compat_stmt: ast.stmt | None = None
    for stmt in tree.body:
        roots = _top_level_import_roots(stmt)
        if not roots:
            continue
        compat_root = next((root for root in roots if root in _PY311_COMPAT_THIRD_PARTY), None)
        if compat_root is not None:
            seen_compat_mod = compat_root
            seen_compat_stmt = stmt
            continue
        if seen_compat_mod is None:
            continue
        stdlib_root = next((root for root in roots if root in _PRE_PY311_STDLIB), None)
        if stdlib_root is None:
            continue
        touched = _line_intersects(stmt, lines) or (
            seen_compat_stmt is not None and _line_intersects(seen_compat_stmt, lines)
        )
        if not touched or _is_suppressed(source_lines, stmt.lineno, "G.FMT.07"):
            continue
        issues.append(
            f"{rel_str}:{stmt.lineno}: G.FMT.07 标准库导入 '{stdlib_root}' 不应位于 '{seen_compat_mod}' 之后"
            f"（上游 CodeCheck 将 {seen_compat_mod} 判为第三方库，请改用 'from {seen_compat_mod} import ...' "
            "并置于其它标准库之后）"
        )
    return issues


def _check_fmt_04(tree: ast.AST, rel_str: str, source_text: str, source_lines: list[str]) -> list[str]:
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Slice) and node.end_lineno is not None and node.end_col_offset is not None:
            spans.append(((node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)))
    if not spans:
        return []
    tokens = list(tokenize.generate_tokens(io.StringIO(source_text).readline))
    issues: list[str] = []
    seen_lines: set[int] = set()
    for idx, tok in enumerate(tokens):
        if idx == 0 or tok.type != tokenize.OP or tok.string != ":":
            continue
        if not any(start <= tok.start < end for start, end in spans):
            continue
        prev = tokens[idx - 1]
        lineno = tok.start[0]
        if prev.end[0] != lineno or prev.end[1] >= tok.start[1] or lineno in seen_lines:
            continue
        seen_lines.add(lineno)
        if not _is_suppressed(source_lines, lineno, "G.FMT.04"):
            issues.append(f"{rel_str}:{lineno}: G.FMT.04 切片冒号前不应有空格（可先提取局部变量再切片）")
    return issues


def _is_literal_constant(expr: ast.AST | None) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.UnaryOp):
        return _is_literal_constant(expr.operand)
    return False


def _check_nam_01_const(tree: ast.Module, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for stmt in tree.body:
        if not _line_intersects(stmt, lines):
            continue
        targets: list[ast.AST] = []
        if isinstance(stmt, ast.Assign) and _is_literal_constant(stmt.value):
            targets = list(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign) and _is_literal_constant(stmt.value):
            targets = [stmt.target]
        for target in targets:
            if not isinstance(target, ast.Name) or _UPPER_CONST_RE.match(target.id):
                continue
            if _is_suppressed(source_lines, target.lineno, "G.NAM.01"):
                continue
            issues.append(f"{rel_str}:{target.lineno}: G.NAM.01 模块级常量 '{target.id}' 应使用 UPPER_CASE 命名")
    return issues


def _walk_scope_nodes(body: list[ast.stmt]):
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _SCOPE_BOUNDARIES):
            continue
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _later_catches_strict_superclass(
    handler: ast.ExceptHandler,
    later: list[ast.ExceptHandler],
) -> bool:
    if not later:
        return False
    if any(other.type is None for other in later):
        return True
    later_resolved = _resolve_exception_classes_many(later)
    later_classes = [cls for _, cls in later_resolved]
    if BaseException in later_classes:
        return True
    if isinstance(handler.type, ast.Tuple):
        current_elts = handler.type.elts
    else:
        current_elts = [handler.type] if handler.type else []
    if not current_elts:
        return False
    current_resolved = _resolve_exception_classes(handler.type)
    if len(current_resolved) < len(current_elts):
        # Project-defined exception: exempt when a later handler catches a broad parent.
        return any(cls in (Exception, RuntimeError, ValueError) for cls in later_classes)
    if not later_classes:
        return False
    return all(
        any(later_cls is not cur_cls and issubclass(cur_cls, later_cls) for later_cls in later_classes)
        for _, cur_cls in current_resolved
    )


def _resolve_exception_classes_many(handlers: list[ast.ExceptHandler]) -> list[tuple[str, type[BaseException]]]:
    items: list[tuple[str, type[BaseException]]] = []
    for other in handlers:
        items.extend(_resolve_exception_classes(other.type))
    return items


def _is_bare_reraise_handler(handler: ast.ExceptHandler) -> bool:
    return len(handler.body) == 1 and isinstance(handler.body[0], ast.Raise) and handler.body[0].exc is None


def _check_err_13(tree: ast.AST, rel_str: str, source_lines: list[str]) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        for idx, handler in enumerate(node.handlers):
            if not _is_bare_reraise_handler(handler):
                continue
            next_idx = idx + 1
            later = node.handlers[next_idx:]
            if _later_catches_strict_superclass(handler, later):
                continue
            if _is_suppressed(source_lines, handler.lineno, "G.ERR.13"):
                continue
            issues.append(
                f"{rel_str}:{handler.lineno}: G.ERR.13 捕获异常后避免直接重新抛出（除非紧跟更宽泛父类 except 守卫）"
            )
    return issues


def _function_signature_intersects(fn: ast.FunctionDef | ast.AsyncFunctionDef, lines: set[int] | None) -> bool:
    if lines is None:
        return True
    end_line = fn.body[0].lineno - 1 if fn.body else (fn.end_lineno or fn.lineno)
    sig_end = max(fn.lineno, end_line)
    return any(ln in lines for ln in range(fn.lineno, sig_end + 1))


def _check_fnm_03(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        arg_count = len(node.args.posonlyargs) + len(node.args.args)
        if arg_count <= _MAX_FUNCTION_ARGS or not _function_signature_intersects(node, lines):
            continue
        if _is_suppressed(source_lines, node.lineno, "G.FNM.03"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.FNM.03 函数 '{node.name}' 参数过多（{arg_count}/{_MAX_FUNCTION_ARGS}），"
            "建议通过 dataclass/namedtuple 封装"
        )
    return issues


def _is_plain_dict_init(expr: ast.AST | None) -> bool:
    if isinstance(expr, (ast.Dict, ast.DictComp)):
        return True
    return isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict"


def _catches_key_error(handlers: list[ast.ExceptHandler]) -> bool:
    for handler in handlers:
        if handler.type is None:
            return True
        if isinstance(handler.type, ast.Name) and handler.type.id in _KEY_ERROR_GUARDS:
            return True
        if isinstance(handler.type, ast.Tuple):
            if any(isinstance(elt, ast.Name) and elt.id in _KEY_ERROR_GUARDS for elt in handler.type.elts):
                return True
    return False


def _collect_local_plain_dicts(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, int]:
    dicts: dict[str, int] = {}
    for node in _walk_scope_nodes(fn.body):
        if isinstance(node, ast.Assign) and _is_plain_dict_init(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id not in dicts:
                    dicts[target.id] = node.lineno
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _is_plain_dict_init(node.value) and node.target.id not in dicts:
                dicts[node.target.id] = node.lineno
    return dicts


def _has_dict_key_guard(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    dict_name: str,
    key_src: str,
    before_line: int,
) -> bool:
    for node in _walk_scope_nodes(fn.body):
        if getattr(node, "lineno", 0) > before_line:
            continue
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            comp = node.comparators[0]
            if isinstance(comp, ast.Name) and comp.id == dict_name and ast.unparse(node.left) == key_src:
                return True
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            target = node.value
            if isinstance(target, ast.Name) and target.id == dict_name and ast.unparse(node.slice) == key_src:
                return True
    return False


def _visit_typ_07_body(
    stmts: list[ast.stmt],
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    local_dicts: dict[str, int],
    *,
    guarded: bool,
    rel_str: str,
    source_lines: list[str],
    lines: set[int] | None,
    issues: list[str],
) -> None:
    stack: list[tuple[ast.AST, bool]] = [(stmt, guarded) for stmt in reversed(stmts)]
    while stack:
        node, is_guarded = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Try):
            in_try = is_guarded or _catches_key_error(node.handlers)
            for stmt in reversed(node.finalbody):
                stack.append((stmt, is_guarded))
            for stmt in reversed(node.orelse):
                stack.append((stmt, is_guarded))
            for handler in reversed(node.handlers):
                stack.append((handler, is_guarded))
            for stmt in reversed(node.body):
                stack.append((stmt, in_try))
            continue
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and not is_guarded:
            if isinstance(node.value, ast.Name) and node.value.id in local_dicts:
                dict_name = node.value.id
                is_dynamic = not isinstance(node.slice, ast.Constant)
                is_after_init = node.lineno > local_dicts[dict_name]
                in_diff = lines is None or node.lineno in lines
                if is_dynamic and is_after_init and in_diff:
                    key_src = ast.unparse(node.slice)
                    if not _has_dict_key_guard(fn, dict_name, key_src, node.lineno):
                        if not _is_suppressed(source_lines, node.lineno, "G.TYP.07"):
                            issues.append(
                                f"{rel_str}:{node.lineno}: G.TYP.07 字典 '{dict_name}[{key_src}]' 取值"
                                "请优先使用 .get() 或捕获 KeyError"
                            )
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append((child, is_guarded))


def _check_typ_07(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local_dicts = _collect_local_plain_dicts(node)
        if not local_dicts:
            continue
        _visit_typ_07_body(
            node.body,
            node,
            local_dicts,
            guarded=False,
            rel_str=rel_str,
            source_lines=source_lines,
            lines=lines,
            issues=issues,
        )
    return issues


def _check_nam_01_func(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _SNAKE_FUNC_RE.match(node.name):
            continue
        if lines is not None and node.lineno not in lines:
            continue
        if _is_suppressed(source_lines, node.lineno, "G.NAM.01"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.NAM.01 函数/方法名 '{node.name}' 应使用 snake_case"
            "（# noqa: N802 无法屏蔽上游 CodeCheck，HTTP Handler 请改用类属性赋值或动态映射绑定）"
        )
    return issues


def _iter_nested_classes(tree: ast.AST):
    for outer in ast.walk(tree):
        if not isinstance(outer, ast.ClassDef):
            continue
        for inner in ast.walk(outer):
            if inner is not outer and isinstance(inner, ast.ClassDef):
                yield inner


def _check_cls_11_nested(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    seen: set[tuple[int, int]] = set()
    for inner in _iter_nested_classes(tree):
        for attr in ast.walk(inner):
            if not isinstance(attr, ast.Attribute):
                continue
            if not attr.attr.startswith("_") or attr.attr.startswith("__"):
                continue
            if not isinstance(attr.value, ast.Name) or attr.value.id in ("self", "cls"):
                continue
            if not _line_intersects(attr, lines):
                continue
            pos = (attr.lineno, attr.col_offset)
            if pos in seen:
                continue
            seen.add(pos)
            if _is_suppressed(source_lines, attr.lineno, "G.CLS.11") or _is_suppressed(
                source_lines, attr.lineno, "SLF001"
            ):
                continue
            issues.append(
                f"{rel_str}:{attr.lineno}: G.CLS.11 嵌套类内避免通过外部变量 '{attr.value.id}.{attr.attr}' "
                "访问受保护成员（请改为公开方法或提前绑定）"
            )
    return issues


def _has_path_sep_concat(node: ast.BinOp) -> bool:
    if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
        if len(node.right.value) > 1 and node.right.value.startswith(("/", "\\")):
            return True
    if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
        if len(node.left.value) > 1 and node.left.value.endswith(("/", "\\")):
            return True
    return False


def _check_fio_05(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Add) or not _line_intersects(node, lines):
            continue
        if not _has_path_sep_concat(node) or _is_suppressed(source_lines, node.lineno, "G.FIO.05"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.FIO.05 避免用 '+' 直接拼接含路径分隔符的字符串"
            "（文件路径用 Path/os.path.join，URL 用 f-string 或 urljoin）"
        )
    return issues


def _check_fmt_08(tree: ast.AST, rel_str: str, source_lines: list[str]) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if len(node.body) != 1 or node.body[0].lineno != node.lineno:
            continue
        if _is_suppressed(source_lines, node.lineno, "G.FMT.08"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.FMT.08 函数/方法体不应与 def 写在同一行（Protocol 存根也须换行）"
        )
    return issues


def _check_fmt_02_type_ignore_length(rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for idx, line in enumerate(source_lines, 1):
        if lines is not None and idx not in lines:
            continue
        if len(line) <= _MAX_LINE_LENGTH or not _TYPE_IGNORE_RE.search(line):
            continue
        if _is_suppressed(source_lines, idx, "G.FMT.02"):
            continue
        issues.append(
            f"{rel_str}:{idx}: G.FMT.02 含 '# type: ignore' 的物理行过长（{len(line)}/{_MAX_LINE_LENGTH}），"
            "Ruff E501 默认豁免但上游 CodeCheck 仍会报错"
        )
    return issues


def _check_fnm_05(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Return) or not isinstance(node.value, ast.Tuple):
            continue
        if len(node.value.elts) <= _MAX_RETURN_TUPLE or not _line_intersects(node, lines):
            continue
        if _is_suppressed(source_lines, node.lineno, "G.FNM.05"):
            continue
        issues.append(
            f"{rel_str}:{node.lineno}: G.FNM.05 单条 return 返回值过多（{len(node.value.elts)}/{_MAX_RETURN_TUPLE}），"
            "请改用 dataclass 或 namedtuple 封装"
        )
    return issues


def _is_sys_exit_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    target = node.func.value
    return node.func.attr == "exit" and isinstance(target, ast.Name) and target.id == "sys"


def _is_system_exit_raise(node: ast.AST) -> bool:
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    exc = node.exc
    if isinstance(exc, ast.Name):
        return exc.id == "SystemExit"
    return isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit"


def _check_err_11(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    seen: set[int] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in _walk_scope_nodes(fn.body):
            lineno = getattr(node, "lineno", 0)
            if lineno in seen or (lines is not None and lineno not in lines):
                continue
            flagged = _is_sys_exit_call(node) or _is_system_exit_raise(node)
            if not flagged and isinstance(node, ast.ExceptHandler) and node.type is not None:
                flagged = any(isinstance(sub, ast.Name) and sub.id == "SystemExit" for sub in ast.walk(node.type))
            if not flagged or _is_suppressed(source_lines, lineno, "G.ERR.11"):
                continue
            seen.add(lineno)
            issues.append(
                f"{rel_str}:{lineno}: G.ERR.11 函数内避免调用 sys.exit()、raise/捕获 SystemExit"
                "（请返回退出码并在顶层 __main__ 中退出）"
            )
    return issues


def _check_fio_01(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _line_intersects(node, lines):
            continue
        if not (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "open"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
        ):
            continue
        has_mode = len(node.args) >= 3 or any(kw.arg == "mode" for kw in node.keywords)
        if has_mode or _is_suppressed(source_lines, node.lineno, "G.FIO.01"):
            continue
        issues.append(f"{rel_str}:{node.lineno}: G.FIO.01 os.open() 必须显式传入 mode 参数（如 mode=0o600）")
    return issues


def _check_nam_01_attr(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if not isinstance(target, ast.Attribute):
                continue
            if not isinstance(target.value, ast.Name) or target.value.id != "self":
                continue
            if _SNAKE_FUNC_RE.match(target.attr):
                continue
            if lines is not None and target.lineno not in lines:
                continue
            if _is_suppressed(source_lines, target.lineno, "G.NAM.01"):
                continue
            issues.append(f"{rel_str}:{target.lineno}: G.NAM.01 实例属性 'self.{target.attr}' 应使用 snake_case 命名")
    return issues


def _check_upstream_noqa(rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for idx, line in enumerate(source_lines, 1):
        if lines is not None and idx not in lines:
            continue
        match = _UPSTREAM_IGNORED_NOQA.search(line)
        if not match:
            continue
        code = match.group(1).upper()
        issues.append(
            f"{rel_str}:{idx}: G.CLS.11/G.EXP.03 上游 CodeCheck 不识别 '# noqa: {code}'，请修复根因而非抑制"
        )
    return issues


def _collect_top_level_bindings(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(stmt.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _check_var_03_local_import(
    tree: ast.Module,
    rel_str: str,
    source_lines: list[str],
    lines: set[int] | None,
) -> list[str]:
    top_names = _collect_top_level_bindings(tree)
    if not top_names:
        return []
    issues: list[str] = []
    seen: set[tuple[int, str]] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in _walk_scope_nodes(fn.body):
            if not isinstance(node, (ast.Import, ast.ImportFrom)) or not _line_intersects(node, lines):
                continue
            bound: list[str] = []
            if isinstance(node, ast.Import):
                bound = [alias.asname or alias.name.split(".", 1)[0] for alias in node.names]
            else:
                bound = [alias.asname or alias.name for alias in node.names if alias.name != "*"]
            for name in bound:
                if name not in top_names or (node.lineno, name) in seen:
                    continue
                if _is_suppressed(source_lines, node.lineno, ("G.VAR.03", "W0621", "redefined-outer-name")):
                    continue
                seen.add((node.lineno, name))
                issues.append(
                    f"{rel_str}:{node.lineno}: G.VAR.03 函数内导入 '{name}' 遮蔽了外层同名符号"
                    "（请改用别名或复用模块级导入）"
                )
    return issues


def _is_protocol_or_subclass(cls_node: ast.ClassDef) -> bool:
    return bool(cls_node.bases)


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Constant):
        return False
    return isinstance(stmt.value.value, str)


def _is_stub_or_del_only_method(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        dec_name = dec.id if isinstance(dec, ast.Name) else (dec.attr if isinstance(dec, ast.Attribute) else "")
        if dec_name in {"staticmethod", "classmethod", "abstractmethod", "property", "override"}:
            return False
    if fn.name.startswith("__") and fn.name.endswith("__"):
        return False
    all_args = _iter_function_args(fn.args)
    if not all_args or all_args[0].arg != "self":
        return False
    body = fn.body
    idx = 1 if body and _is_docstring_stmt(body[0]) else 0
    remaining = body[idx:]
    if not remaining:
        return True
    if len(remaining) == 1:
        stmt = remaining[0]
        if isinstance(stmt, ast.Pass):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            return True
        if isinstance(stmt, ast.Delete) and all(
            isinstance(t, ast.Name) and t.id != "self" for t in stmt.targets
        ):
            return True
    return False


def _check_cls_07_stub(tree: ast.AST, rel_str: str, source_lines: list[str], lines: set[int] | None) -> list[str]:
    issues: list[str] = []
    for cls_node in ast.walk(tree):
        if not isinstance(cls_node, ast.ClassDef) or _is_protocol_or_subclass(cls_node):
            continue
        for stmt in cls_node.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if lines is not None and stmt.lineno not in lines:
                continue
            if not _is_stub_or_del_only_method(stmt):
                continue
            if _is_suppressed(source_lines, stmt.lineno, ("G.CLS.07", "PLR6301")):
                continue
            issues.append(
                f"{rel_str}:{stmt.lineno}: G.CLS.07 方法 '{stmt.name}' 未使用 self，建议改为 @staticmethod/@classmethod"
            )
    return issues


def check_file(root: Path, rel: Path, *, diff_only: bool = False, base: str = "HEAD") -> list[str]:
    """Run custom AST CodeCheck rules on one Python file relative to root."""
    if rel.parts and rel.parts[0] in _EXCLUDED_ROOTS:
        return []
    if rel.parts and rel.parts[0] == "tests":
        try:
            import test_rules
        except ModuleNotFoundError:
            from scripts.agent_lint import test_rules

        return test_rules.check_test_file(root, rel, diff_only=diff_only, base=base)
    full_path = root / rel
    if not full_path.is_file() or full_path.is_symlink():
        return []
    try:
        source_text = full_path.read_text(encoding="utf-8")
        tree = ast.parse(source_text, filename=rel.as_posix())
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    source_lines = source_text.splitlines()
    rel_str = rel.as_posix()
    lines = changed_lines(root, rel, base=base) if diff_only else None
    issues = _check_err_09(tree, rel_str, source_lines)
    issues.extend(_check_err_11(tree, rel_str, source_lines, lines))
    issues.extend(_check_err_13(tree, rel_str, source_lines))
    issues.extend(_check_opr_04(tree, rel_str, source_lines))
    issues.extend(_check_ser_03(tree, rel_str, source_lines))
    issues.extend(_check_psl_03(tree, rel_str, source_lines, lines))
    issues.extend(_check_fmt_02_type_ignore_length(rel_str, source_lines, lines))
    issues.extend(_check_fmt_04(tree, rel_str, source_text, source_lines))
    issues.extend(_check_fmt_07_compat(tree, rel_str, source_lines, lines))
    issues.extend(_check_fmt_08(tree, rel_str, source_lines))
    issues.extend(_check_fnm_03(tree, rel_str, source_lines, lines))
    issues.extend(_check_fnm_05(tree, rel_str, source_lines, lines))
    issues.extend(_check_fio_01(tree, rel_str, source_lines, lines))
    issues.extend(_check_typ_07(tree, rel_str, source_lines, lines))
    issues.extend(_check_typ_08(tree, rel_str, source_lines, lines))
    issues.extend(_check_exp_04(tree, rel_str, source_lines, lines))
    issues.extend(_check_nam_01_const(tree, rel_str, source_lines, lines))
    issues.extend(_check_nam_01_attr(tree, rel_str, source_lines, lines))
    issues.extend(_check_nam_01_func(tree, rel_str, source_lines, lines))
    issues.extend(_check_nam_04_args(tree, rel_str, source_lines, lines))
    issues.extend(_check_cls_07_stub(tree, rel_str, source_lines, lines))
    issues.extend(_check_cls_11_nested(tree, rel_str, source_lines, lines))
    issues.extend(_check_fio_05(tree, rel_str, source_lines, lines))
    issues.extend(_check_var_03_local_import(tree, rel_str, source_lines, lines))
    issues.extend(_check_upstream_noqa(rel_str, source_lines, lines))
    return issues


def check_files(root: Path, files: list[Path], *, diff_only: bool = False, base: str = "HEAD") -> list[str]:
    """Run custom AST CodeCheck rules across relative Python paths."""
    issues: list[str] = []
    for rel in files:
        issues.extend(check_file(root, rel, diff_only=diff_only, base=base))
    return issues


_find_ruff = find_ruff


def ruff_diagnostics(root: Path, ruff: str | None, files: list[Path]) -> list[str]:
    """Run configured Ruff checks across relative Python paths."""
    if not files:
        return []
    if ruff is None:
        return ["找不到 Ruff，请安装项目的开发依赖。"]
    result = subprocess.run(
        [ruff, "check", "--no-fix", "--output-format=concise", "--", *(rel.as_posix() for rel in files)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return []
    text = (result.stdout + result.stderr).strip()
    return text.splitlines() if text else []


def plr6301_diagnostics(
    root: Path,
    ruff: str,
    files: list[Path],
    *,
    diff_only: bool = True,
    base: str = "HEAD",
) -> list[str]:
    """Report Ruff PLR6301 hits only on added/modified non-test method lines."""
    prod_files = [rel for rel in files if rel.parts and rel.parts[0] != "tests"]
    if not prod_files:
        return []
    result = subprocess.run(
        [
            ruff,
            "check",
            "--no-fix",
            "--preview",
            "--select",
            "PLR6301",
            "--output-format=concise",
            "--",
            *(rel.as_posix() for rel in prod_files),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return []
    cached_diff: dict[str, set[int] | None] = {}
    issues: list[str] = []
    for raw_line in result.stdout.splitlines():
        match = _CONCISE_RE.match(raw_line)
        if not match:
            continue
        if not diff_only:
            issues.append(raw_line)
            continue
        file_str, line_str = match.group(1), match.group(2)
        if file_str not in cached_diff:
            cached_diff[file_str] = changed_lines(root, Path(file_str), base=base)
        diff = cached_diff[file_str]
        if diff is None or int(line_str) in diff:
            issues.append(raw_line)
    return issues


def _relative_to_root(root: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    if not path.is_absolute():
        return path
    try:
        return path.resolve().relative_to(root.resolve())
    except ValueError:
        return path


def _source_lines_cached(root: Path, rel: Path, cache: dict[str, list[str]]) -> list[str]:
    key = rel.as_posix()
    if key not in cache:
        full = root / rel
        cache[key] = full.read_text(encoding="utf-8", errors="ignore").splitlines() if full.is_file() else []
    return cache[key]


def _pylint_execution_failed(
    returncode: int,
    *,
    unmapped_error: bool,
    seen_mapped_error: bool,
) -> bool:
    if (returncode & 33) or unmapped_error:
        return True
    return bool(returncode & 2) and not seen_mapped_error


def pylint_diagnostics(
    root: Path,
    pylint: str | None,
    files: list[Path],
    *,
    diff_only: bool = True,
    base: str = "HEAD",
) -> list[str]:
    """Run whitelist Pylint semantic rules across changed non-test Python files."""
    prod_files = [
        rel
        for rel in files
        if rel.parts and rel.parts[0] != "tests" and _is_valid_python_rel(root, rel)
    ]
    if not prod_files:
        return []
    if pylint is None:
        return [
            "PYLINT_MISSING 未检测到 pylint，无法运行白名单语义层检查（G.FNM.01/G.VAR.03 等）；"
            "请按需安装依赖组：uv sync --group codecheck"
        ]
    result = subprocess.run(
        [
            pylint,
            "--score=n",
            "--persistent=n",
            "--reports=n",
            "--disable=all",
            f"--enable={','.join(PYLINT_ENABLE_SYMBOLS)}",
            "--msg-template={path}:{line}:{column}: {msg_id} ({symbol}): {msg}",
            "--",
            *(rel.as_posix() for rel in prod_files),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    cached_diff: dict[str, set[int] | None] = {}
    cached_lines: dict[str, list[str]] = {}
    issues: list[str] = []
    unmapped_error = False
    seen_mapped_error = False
    for raw_line in result.stdout.splitlines():
        match = _PYLINT_RE.match(raw_line)
        if not match:
            continue
        file_str, line_str, _, msg_id, symbol, msg = match.groups()
        mapping = PYLINT_RULE_MAP.get(msg_id)
        if mapping is None:
            if msg_id.startswith(("E", "F")):
                unmapped_error = True
            continue
        if msg_id.startswith("E"):
            seen_mapped_error = True
        _, rule_id = mapping
        rel = _relative_to_root(root, file_str)
        rel_posix = rel.as_posix()
        lineno = int(line_str)
        if diff_only:
            if rel_posix not in cached_diff:
                cached_diff[rel_posix] = changed_lines(root, rel, base=base)
            diff = cached_diff[rel_posix]
            if diff is not None and lineno not in diff:
                continue
        src_lines = _source_lines_cached(root, rel, cached_lines)
        if _is_suppressed(src_lines, lineno, (rule_id, msg_id, symbol)):
            continue
        issues.append(f"{rel_posix}:{lineno}: {rule_id} [{msg_id}/{symbol}] {msg}")
    if _pylint_execution_failed(
        result.returncode,
        unmapped_error=unmapped_error,
        seen_mapped_error=seen_mapped_error,
    ):
        detail = (result.stderr or result.stdout).strip() or f"exit={result.returncode}"
        issues.append(f"PYLINT_ERROR Pylint 执行失败：{detail}")
    return issues


def _normalize_files(root: Path, files: list[Path]) -> list[Path]:
    resolved_root = root.resolve()
    normalized: set[Path] = set()
    for item in files:
        rel = _relative_to_root(resolved_root, str(item)) if item.is_absolute() else item
        if _is_valid_python_rel(resolved_root, rel):
            normalized.add(rel)
    return sorted(normalized)


def run_all_checks(
    root: Path,
    files: list[Path],
    *,
    diff_only: bool = True,
    base: str = "HEAD",
    include_ruff: bool = True,
    include_pylint: bool = True,
) -> list[str]:
    """Run unified Ruff, custom AST, diff-scoped PLR6301, and whitelist Pylint checks."""
    valid_files = _normalize_files(root, files)
    if not valid_files:
        return []
    issues: list[str] = []
    ruff = find_ruff() if include_ruff else None
    if include_ruff:
        issues.extend(ruff_diagnostics(root, ruff, valid_files))
    issues.extend(check_files(root, valid_files, diff_only=diff_only, base=base))
    if include_ruff and ruff is not None:
        issues.extend(plr6301_diagnostics(root, ruff, valid_files, diff_only=diff_only, base=base))
    if include_pylint:
        issues.extend(pylint_diagnostics(root, find_pylint(), valid_files, diff_only=diff_only, base=base))
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Python files with unified diff-aware CodeCheck rules.")
    parser.add_argument("--changed-lines", action="store_true", help="Restrict diff-scoped rules to changed lines.")
    parser.add_argument(
        "--all-lines",
        action="store_true",
        help="Check all lines in target files instead of diff only.",
    )
    parser.add_argument("--ast-only", action="store_true", help="Run only custom AST rules without Ruff or Pylint.")
    parser.add_argument("--base", default="HEAD", help="Base git ref used for diff discovery and line filtering.")
    parser.add_argument("files", nargs="*", help="Python files relative to repository root (defaults to git diff).")
    args = parser.parse_args(argv)

    root = Path.cwd().resolve()
    logging.basicConfig(stream=sys.stdout, format="%(message)s")
    if args.files:
        rels = [Path(item) for item in args.files]
        diff_only = args.changed_lines or (args.base != "HEAD" and not args.all_lines)
    else:
        try:
            rels = discover_changed_python_files(root, base=args.base)
        except (ValueError, FileNotFoundError) as exc:
            logging.error("%s", exc)
            return 2
        diff_only = not args.all_lines

    if args.ast_only:
        issues = check_files(root, rels, diff_only=diff_only, base=args.base)
    else:
        issues = run_all_checks(root, rels, diff_only=diff_only, base=args.base)
    if issues:
        for issue in issues:
            logging.error("%s", issue)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
