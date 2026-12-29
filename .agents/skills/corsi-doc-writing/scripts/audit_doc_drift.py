# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only soft audit helper for flexible documentation drift candidates."""

from __future__ import annotations

import argparse
import io
import json
import logging
import re
import shlex
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[4]
LOGGER = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\bCORSI_[A-Z0-9_]+\b")
_ENV_YAML_KEY_RE = re.compile(r"\b(?:checkout_env|archive_env)\s*:\s*CORSI_[A-Z0-9_]+\b")
_CODE_SUFFIXES = frozenset({".py", ".yaml", ".yml", ".cjs", ".js", ".sh"})
_URL_RE = re.compile(r"https?://\S+")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

_LEGACY_LAYOUT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_./-])config/defaults/"), "config/defaults/"),
    (re.compile(r"(?<![A-Za-z0-9_./-])config/broker\.yaml\b"), "config/broker.yaml"),
    (re.compile(r"(?<![A-Za-z0-9_./-])config/official_cases\.json\b"), "config/official_cases.json"),
    (
        re.compile(r"(?<![A-Za-z0-9_./-])corsi/orchestration/(?:common|algorithms)/"),
        "corsi/orchestration/{common,algorithms}/",
    ),
    (re.compile(r"(?<![A-Za-z0-9_./-])src/corsi/"), "src/corsi/"),
    (re.compile(r"(?<![A-Za-z0-9_./-])apps/rsi_lab/"), "apps/rsi_lab/"),
    (re.compile(r"(?<![A-Za-z0-9_./-])containers/corsi/"), "containers/corsi/"),
    (
        re.compile(r"(?<![A-Za-z0-9_./-])adapters/(?:benchmarks|workers|targets)/"),
        "adapters/{benchmarks,workers,targets}/",
    ),
    (re.compile(r"(?<![A-Za-z0-9_./-])agents/<"), "agents/<"),
)

_ALL_SECTIONS = ("env", "inline_cli", "legacy_paths")


def _iter_readme_docs_examples(root: Path, *, include_changelog: bool = False) -> list[Path]:
    files: list[Path] = []
    for name in ("README.md", "README.zh.md"):
        candidate = root / name
        if candidate.is_file():
            files.append(candidate)
    if include_changelog:
        changelog = root / "CHANGELOG.md"
        if changelog.is_file():
            files.append(changelog)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(docs_dir.rglob("*.md")))
    examples_dir = root / "examples"
    if examples_dir.is_dir():
        files.extend(sorted(examples_dir.glob("*/README.md")))
    return files


def _collect_code_env_vars(root: Path) -> set[str]:
    found: set[str] = set()
    for subdir in ("corsi", "plugins", "scripts"):
        base = root / subdir
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix not in _CODE_SUFFIXES and path.name != "Dockerfile":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            found.update(_ENV_VAR_RE.findall(text))
    return found


def audit_env_vars(root: Path) -> list[dict[str, Any]]:
    """List CORSI_* variables in docs/README/CHANGELOG/examples not found in source code."""
    code_vars = _collect_code_env_vars(root)
    docs: list[Path] = []
    for name in ("README.md", "README.zh.md", "CHANGELOG.md"):
        candidate = root / name
        if candidate.is_file():
            docs.append(candidate)
    for lang in ("zh", "en"):
        lang_dir = root / "docs" / lang
        if lang_dir.is_dir():
            docs.extend(sorted(lang_dir.rglob("*.md")))
    examples_dir = root / "examples"
    if examples_dir.is_dir():
        docs.extend(sorted(examples_dir.glob("*/README.md")))

    grouped: dict[str, list[str]] = {}
    for doc in docs:
        rel = doc.relative_to(root).as_posix()
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            custom_keys = set(_ENV_VAR_RE.findall(" ".join(_ENV_YAML_KEY_RE.findall(line))))
            for match in _ENV_VAR_RE.finditer(line):
                var_name = match.group(0)
                next_char = line[match.end()] if match.end() < len(line) else ""
                if next_char == "*" or var_name in custom_keys:
                    continue
                if var_name not in code_vars:
                    grouped.setdefault(var_name, []).append(f"{rel}:{lineno}")
    return [{"var": name, "locations": locs} for name, locs in sorted(grouped.items())]


def _ensure_cli_importable(root: Path) -> tuple[Any, type[BaseException]]:
    target = root if (root / "corsi" / "cli" / "main.py").is_file() else DEFAULT_ROOT
    target_str = str(target)
    if target_str not in sys.path:
        sys.path.append(target_str)
    from corsi.cli.main import _ArgumentExit, _parser

    return _parser(), _ArgumentExit


def _normalize_inline_argv(raw: str) -> list[str] | None:
    cleaned = re.sub(r"^\$\s+", "", raw.strip())
    cleaned = re.sub(r"<[^>]+>", "dummy", cleaned)
    cleaned = re.sub(r"(?:\d*>>?|&>)\s*(?:/dev/null|&\d+|[^\s]+)", "", cleaned).strip()
    try:
        parts = shlex.split(cleaned)
    except ValueError:
        return None
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[0]):
        parts.pop(0)
    if len(parts) >= 2 and parts[0] == "uv" and parts[1] == "run":
        parts = parts[2:]
        while parts and parts[0].startswith("-"):
            step = 2 if parts[0] in ("--python", "--extra", "--with", "--directory") else 1
            parts = parts[step:]
    if len(parts) >= 3 and re.match(r"^python3?(?:\.\d+)?$", parts[0]) and parts[1] == "-m":
        if parts[2] == "corsi":
            parts = ["corsi", *parts[3:]]
    if not parts or parts[0] != "corsi":
        return None
    argv = parts[1:]
    if not argv:
        return None
    if any(tok in {"COMMAND", "ACTION", "..."} for tok in argv):
        return None
    if any("{" in tok or "}" in tok for tok in argv):
        return None
    first_has_slash = "/" in argv[0] and not argv[0].startswith(("/", "./", "../", "-"))
    if first_has_slash and not Path(argv[0]).suffix:
        return None
    if any(tok.startswith(("(", "|")) or tok.endswith(")") for tok in argv):
        return None
    if len(argv) == 1 and not argv[0].startswith("-"):
        return None
    return argv


def _is_ignorable_inline_error(last_line: str) -> bool:
    if "the following arguments are required:" in last_line:
        return True
    if "expected one argument" in last_line:
        return True
    return "one of the arguments" in last_line and "is required" in last_line


def _iter_inline_backticks(path: Path) -> list[tuple[int, str]]:
    in_fence = False
    found: list[tuple[int, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if raw.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in _INLINE_CODE_RE.finditer(raw):
            token = match.group(1).strip()
            if re.search(r"\bcorsi\b", token):
                found.append((lineno, token))
    return found


def audit_inline_cli(root: Path) -> list[dict[str, str]]:
    """List inline backtick `corsi ...` snippets that fail parser checks for contextual review."""
    parser, argument_exit = _ensure_cli_importable(root)
    findings: list[dict[str, str]] = []
    for doc in _iter_readme_docs_examples(root):
        rel = doc.relative_to(root).as_posix()
        for lineno, snippet in _iter_inline_backticks(doc):
            argv = _normalize_inline_argv(snippet)
            if argv is None:
                continue
            buf_out, buf_err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    parser.parse_args(argv)
            except argument_exit as exc:
                if exc.code == 0:
                    continue
                raw_err = (getattr(exc, "message", "") or buf_err.getvalue()).strip()
                last_line = raw_err.splitlines()[-1] if raw_err else f"exit {exc.code}"
                if _is_ignorable_inline_error(last_line):
                    continue
                findings.append({"location": f"{rel}:{lineno}", "snippet": snippet, "error": last_line})
    return findings


def audit_legacy_paths(root: Path) -> list[dict[str, str]]:
    """List retired pre-refactor path patterns across README, docs, tests/README.md, and examples."""
    docs = _iter_readme_docs_examples(root)
    tests_readme = root / "tests" / "README.md"
    if tests_readme.is_file():
        docs.append(tests_readme)

    findings: list[dict[str, str]] = []
    for doc in docs:
        rel = doc.relative_to(root).as_posix()
        for lineno, raw_line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            cleaned = _URL_RE.sub("", raw_line)
            for pattern, label in _LEGACY_LAYOUT_PATTERNS:
                if pattern.search(cleaned):
                    findings.append(
                        {"location": f"{rel}:{lineno}", "pattern": label, "line": raw_line.strip()}
                    )
    return findings


def _format_text(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "CO-RSI doc drift soft audit (advisory only; review each candidate in context).",
        "Distinguish intentional example vars, counter-examples, game paths, and historical notes from real drift.",
    ]
    if "env_vars" in report:
        items = report["env_vars"]
        lines.append(f"\n[env_vars] {len(items)} CORSI_* candidate(s) not found in corsi/, plugins/, or scripts/:")
        for item in items:
            locs = ", ".join(item["locations"][:5])
            extra = f" (+{len(item['locations']) - 5} more)" if len(item["locations"]) > 5 else ""
            lines.append(f"  - {item['var']}: {locs}{extra}")
        if not items:
            lines.append("  (none)")

    if "inline_cli" in report:
        items = report["inline_cli"]
        lines.append(f"\n[inline_cli] {len(items)} inline backtick CLI candidate(s):")
        for item in items:
            lines.append(f"  - {item['location']} `{item['snippet']}` -> {item['error']}")
        if not items:
            lines.append("  (none)")

    if "legacy_paths" in report:
        items = report["legacy_paths"]
        lines.append(f"\n[legacy_paths] {len(items)} pre-refactor path candidate(s):")
        for item in items:
            lines.append(f"  - {item['location']} [{item['pattern']}]: {item['line']}")
        if not items:
            lines.append("  (none)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(
        description="Read-only soft audit for flexible doc drift candidates (always exits 0)."
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Repository root directory.")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format.")
    parser.add_argument(
        "--only",
        action="append",
        choices=_ALL_SECTIONS,
        help="Limit audit to selected section(s); repeatable. Defaults to all three.",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    selected = tuple(args.only) if args.only else _ALL_SECTIONS

    report: dict[str, Any] = {}
    if "env" in selected:
        report["env_vars"] = audit_env_vars(root)
    if "inline_cli" in selected:
        report["inline_cli"] = audit_inline_cli(root)
    if "legacy_paths" in selected:
        report["legacy_paths"] = audit_legacy_paths(root)

    if args.format == "json":
        LOGGER.info("%s", json.dumps(report, ensure_ascii=False, indent=2))
    else:
        LOGGER.info("%s", _format_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
