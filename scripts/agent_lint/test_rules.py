# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lightweight AST lint rules for Python test files (T.PRM.01, T.PRM.02, T.PRM.03).

Rules:
- T.PRM.01: Flag `for` loops inside test functions that drive `pytest.raises(...)` or
  iterate over a literal case table calling a function under test with `assert`
  (prefer `@pytest.mark.parametrize` for isolated failure reporting).
  Exemption: `# test-lint: allow-loop` or `# noqa: T.PRM.01`.
- T.PRM.02: Flag stacked `@pytest.mark.parametrize` decorators (>= 2) or
  `itertools.product(...)` inside `@pytest.mark.parametrize` (avoid Cartesian explosions).
  Exemption: `# test-lint: allow-cartesian` or `# noqa: T.PRM.02`.
- T.PRM.03: Flag `@pytest.mark.parametrize` tables with > 20 statically known cases
  (prefer equivalence-class sampling).
  Exemption: `# test-lint: allow-large-table` or `# noqa: T.PRM.03`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_MAX_PARAM_CASES = 20
_TRIVIAL_CALL_NAMES = frozenset(
    {
        "len",
        "isinstance",
        "set",
        "list",
        "tuple",
        "dict",
        "str",
        "int",
        "float",
        "bool",
        "hasattr",
        "getattr",
        "any",
        "all",
        "sorted",
        "enumerate",
        "zip",
        "range",
        "repr",
        "type",
        "Path",
    }
)
_EXEMPT_PATTERNS = {
    "T.PRM.01": re.compile(r"#\s*(?:test-lint:\s*allow-loop|noqa:\s*[^#\n]*\bT\.PRM\.01\b)", re.IGNORECASE),
    "T.PRM.02": re.compile(r"#\s*(?:test-lint:\s*allow-cartesian|noqa:\s*[^#\n]*\bT\.PRM\.02\b)", re.IGNORECASE),
    "T.PRM.03": re.compile(r"#\s*(?:test-lint:\s*allow-large-table|noqa:\s*[^#\n]*\bT\.PRM\.03\b)", re.IGNORECASE),
}


def _is_test_file(rel: Path) -> bool:
    if not rel.parts or rel.parts[0] != "tests" or rel.suffix != ".py":
        return False
    name = rel.name
    return name.startswith("test_") or name.endswith("_test.py")


def _line_intersects(node: ast.AST, lines: set[int] | None) -> bool:
    if lines is None:
        return True
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", start) or start
    return any(ln in lines for ln in range(start, end + 1))


def _is_exempt(source_lines: list[str], lineno: int, rule_id: str, fallback_line: int | None = None) -> bool:
    pattern = _EXEMPT_PATTERNS[rule_id]
    check_lines = [lineno]
    if fallback_line is not None and fallback_line != lineno:
        check_lines.append(fallback_line)
    for ln in check_lines:
        if 1 <= ln <= len(source_lines) and pattern.search(source_lines[ln - 1]):
            return True
    return False


def _is_pytest_raises_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "raises":
        if isinstance(func.value, ast.Name) and func.value.id == "pytest":
            return True
    return isinstance(func, ast.Name) and func.id == "raises"


def _is_literal_case_collection(node: ast.AST) -> bool:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return len(node.elts) >= 2
    if isinstance(node, ast.Dict):
        return len(node.keys) >= 2
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "items":
        return isinstance(node.func.value, ast.Dict) and len(node.func.value.keys) >= 2
    return False


def _body_has_non_trivial_call(body_nodes: list[ast.AST]) -> bool:
    for node in body_nodes:
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in _TRIVIAL_CALL_NAMES:
            continue
        return True
    return False


def _iter_loop_body_nodes(loop: ast.For | ast.AsyncFor) -> list[ast.AST]:
    collected: list[ast.AST] = []
    stack: list[ast.AST] = list(loop.body)
    while stack:
        current = stack.pop()
        collected.append(current)
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return collected


def _check_prm_01_loops(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_str: str,
    source_lines: list[str],
    lines: set[int] | None,
) -> list[str]:
    issues: list[str] = []
    stack: list[ast.AST] = list(fn.body)
    loops: list[ast.For | ast.AsyncFor] = []
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(current, (ast.For, ast.AsyncFor)):
            loops.append(current)
            continue
        stack.extend(ast.iter_child_nodes(current))

    for loop in sorted(loops, key=lambda item: item.lineno):
        if not _line_intersects(loop, lines):
            continue
        if _is_exempt(source_lines, loop.lineno, "T.PRM.01", fallback_line=fn.lineno):
            continue
        body_nodes = _iter_loop_body_nodes(loop)
        has_raises = any(_is_pytest_raises_call(node) for node in body_nodes)
        has_assert = any(isinstance(node, ast.Assert) for node in body_nodes)
        is_literal_table = (
            _is_literal_case_collection(loop.iter) and has_assert and _body_has_non_trivial_call(body_nodes)
        )
        if has_raises:
            issues.append(
                f"{rel_str}:{loop.lineno}: T.PRM.01 测试函数 '{fn.name}' 在循环内调用 pytest.raises()，"
                "请改用 @pytest.mark.parametrize 以隔离每条用例（状态机序列可加 # test-lint: allow-loop）"
            )
        elif is_literal_table:
            issues.append(
                f"{rel_str}:{loop.lineno}: T.PRM.01 测试函数 '{fn.name}' 遍历字面量用例表并断言，"
                "请改用 @pytest.mark.parametrize 以避免首条失败遮蔽后续用例（多步流程可加 # test-lint: allow-loop）"
            )
    return issues


def _is_parametrize_decorator(dec: ast.expr) -> ast.Call | None:
    if not isinstance(dec, ast.Call):
        return None
    func = dec.func
    if not isinstance(func, ast.Attribute) or func.attr != "parametrize":
        return None
    target = func.value
    if not isinstance(target, ast.Attribute) or target.attr != "mark":
        return None
    if isinstance(target.value, ast.Name) and target.value.id == "pytest":
        return dec
    return None


def _is_product_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "product":
        return isinstance(func.value, ast.Name) and func.value.id == "itertools"
    return isinstance(func, ast.Name) and func.id == "product"


def _collect_module_consts(tree: ast.Module) -> dict[str, ast.expr]:
    consts: dict[str, ast.expr] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            consts[stmt.targets[0].id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            consts[stmt.target.id] = stmt.value
    return consts


def _static_len(expr: ast.expr, consts: dict[str, ast.expr], _depth: int = 0) -> int | None:
    if _depth > 4:
        return None
    if isinstance(expr, ast.Name) and expr.id in consts:
        return _static_len(consts[expr.id], consts, _depth + 1)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        total = 0
        for elt in expr.elts:
            if isinstance(elt, ast.Starred):
                part = _static_len(elt.value, consts, _depth + 1)
                if part is None:
                    return None
                total += part
            else:
                total += 1
        return total
    if isinstance(expr, ast.ListComp) and len(expr.generators) == 1 and not expr.generators[0].ifs:
        return _static_len(expr.generators[0].iter, consts, _depth + 1)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "split":
        target = expr.func.value
        sep = expr.args[0].value if expr.args and isinstance(expr.args[0], ast.Constant) else None
        is_str_target = isinstance(target, ast.Constant) and isinstance(target.value, str)
        if is_str_target and isinstance(sep, str) and sep:
            return len(target.value.split(sep))
    return None


def _check_prm_02_and_03(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    consts: dict[str, ast.expr],
    rel_str: str,
    source_lines: list[str],
    lines: set[int] | None,
) -> list[str]:
    issues: list[str] = []
    param_calls = []
    for dec in fn.decorator_list:
        matched = _is_parametrize_decorator(dec)
        if matched is not None:
            param_calls.append(matched)
    if not param_calls:
        return issues

    if len(param_calls) >= 2:
        touched = any(_line_intersects(call, lines) for call in param_calls) or (
            lines is None or fn.lineno in lines
        )
        if touched and not _is_exempt(source_lines, param_calls[0].lineno, "T.PRM.02", fallback_line=fn.lineno):
            issues.append(
                f"{rel_str}:{param_calls[0].lineno}: T.PRM.02 测试函数 '{fn.name}' 叠加了 "
                f"{len(param_calls)} 层 @pytest.mark.parametrize（笛卡尔积展开），"
                "请合并为按等价类采样的单表（确需全组合可加 # test-lint: allow-cartesian）"
            )

    for call in param_calls:
        if len(call.args) < 2:
            continue
        argvalues = call.args[1]
        if any(_is_product_call(node) for node in ast.walk(argvalues)):
            if _line_intersects(call, lines) and not _is_exempt(
                source_lines, call.lineno, "T.PRM.02", fallback_line=fn.lineno
            ):
                issues.append(
                    f"{rel_str}:{call.lineno}: T.PRM.02 测试函数 '{fn.name}' 在 parametrize 中使用 product() "
                    "构造笛卡尔积，请改为等价类单表（确需全组合可加 # test-lint: allow-cartesian）"
                )
        count = _static_len(argvalues, consts)
        if count is not None and count > _MAX_PARAM_CASES:
            if _line_intersects(call, lines) and not _is_exempt(
                source_lines, call.lineno, "T.PRM.03", fallback_line=fn.lineno
            ):
                issues.append(
                    f"{rel_str}:{call.lineno}: T.PRM.03 测试函数 '{fn.name}' 的 parametrize 表包含 {count} 条用例"
                    f"（上限 {_MAX_PARAM_CASES}），请按等价类收敛（注册表全量契约可加 # test-lint: allow-large-table）"
                )
    return issues


def check_test_file(
    root: Path,
    rel: Path,
    *,
    diff_only: bool = False,
    base: str = "HEAD",
    lines: set[int] | None = None,
) -> list[str]:
    """Run lightweight AST lint rules on one test file relative to root."""
    if not _is_test_file(rel):
        return []
    full_path = root / rel
    if not full_path.is_file() or full_path.is_symlink():
        return []
    try:
        source_text = full_path.read_text(encoding="utf-8")
        tree = ast.parse(source_text, filename=rel.as_posix())
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    if diff_only and lines is None:
        try:
            from python_rules import changed_lines
        except ModuleNotFoundError:
            from scripts.agent_lint.python_rules import changed_lines

        lines = changed_lines(root, rel, base=base)
    source_lines = source_text.splitlines()
    rel_str = rel.as_posix()
    consts = _collect_module_consts(tree)
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        issues.extend(_check_prm_01_loops(node, rel_str, source_lines, lines))
        issues.extend(_check_prm_02_and_03(node, consts, rel_str, source_lines, lines))
    return issues
