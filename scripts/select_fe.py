#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select and execute local first-class JavaScript/frontend tests."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from time import perf_counter
from typing import Any

try:
    import _selection_common as selection_common
except ModuleNotFoundError:
    from scripts import _selection_common as selection_common

LOG = logging.getLogger(__name__)
OUT_LOG = logging.getLogger(f"{__name__}.stdout")
ROOT = Path(__file__).resolve().parent.parent
FE_RULES_REL = "scripts/fe_selection.json"
FE_SELECTOR_REL = "scripts/select_fe.py"
COMMON_SELECTOR_REL = "scripts/_selection_common.py"
VALID_TIERS = ("unit", "integration", "browser")
JS_TEST_SUFFIXES = (".cjs", ".mjs", ".js")
FE_WATCH_PREFIXES = (
    "corsi/lab/static/",
    "corsi/lab/frontend/",
    "plugins/rsi-lab/frontend/",
    "tests/frontend/",
    "tests/plugins/rsi_lab/",
)
FE_WATCH_SUFFIXES = (".js", ".cjs", ".mjs", ".css", ".html")
DEFAULT_CHROME_PATHS = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",)
RULE_FAILURE = 7


class RuleError(ValueError):
    """Raised when scripts/fe_selection.json violates schema or repository invariants."""


@dataclass
class FePlan:
    """Scoped frontend test execution plan for a change set."""

    targets: list[str]
    matched_groups: dict[str, list[str]] = field(default_factory=dict)
    tiers_by_target: dict[str, str] = field(default_factory=dict)
    unmatched_fe: list[str] = field(default_factory=list)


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


def find_playwright_core(root: Path) -> bool:
    """Return True when playwright-core is installed under repo node_modules."""
    pkg_dir = root / "node_modules" / "playwright-core"
    return pkg_dir.is_dir() and (pkg_dir / "package.json").is_file()


def _find_playwright_cached_chromium() -> str | None:
    custom_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    cache_roots: list[Path] = []
    if custom_path:
        cache_roots.append(Path(custom_path))
    cache_roots.extend(
        (
            Path.home() / "Library" / "Caches" / "ms-playwright",
            Path.home() / ".cache" / "ms-playwright",
        ),
    )
    patterns = (
        "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-linux/chrome",
        "chromium_headless_shell-*/chrome-*/chrome-headless-shell",
    )
    for cache_root in cache_roots:
        if not cache_root.is_dir():
            continue
        for pattern in patterns:
            for candidate in sorted(cache_root.glob(pattern), reverse=True):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate.absolute())
    return None


def find_browser_executable() -> str | None:
    """Locate a local Chromium/Chrome binary for Playwright browser smoke tests."""
    override = os.environ.get("CORSI_CHROME_BIN", "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
        return None
    for raw in DEFAULT_CHROME_PATHS:
        candidate = Path(raw)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
    for cmd in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(cmd)
        if found:
            return str(Path(found).absolute())
    return _find_playwright_cached_chromium()


def _check_browser_prereqs(
    root: Path,
    *,
    has_playwright: bool | None = None,
    browser: str | None = None,
) -> list[str]:
    errors: list[str] = []
    pw_ok = find_playwright_core(root) if has_playwright is None else has_playwright
    if not pw_ok:
        errors.append(
            "FE_PLAYWRIGHT_MISSING 未检测到 playwright-core；请运行 npm install（安装本地前端开发依赖）。"
        )
    chrome_bin = find_browser_executable() if browser is None else browser
    if not chrome_bin:
        errors.append(
            "FE_BROWSER_MISSING 未检测到可用 Chrome/Chromium 可执行文件；"
            "请安装 Google Chrome / Chromium、设置 CORSI_CHROME_BIN，"
            "或运行 npx playwright-core install chromium。"
        )
    return errors


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RuleError(f"duplicate field or group name {key!r}")
        result[key] = value
    return result


def _matches_pattern(path: str, pattern: str) -> bool:
    return path.startswith(pattern) if pattern.endswith("/") else path == pattern


def _validate_canonical_path(path: Any, label: str, *, allow_dir: bool) -> str:
    if not isinstance(path, str) or not path:
        raise RuleError(f"{label}: expected non-empty path string, got {path!r}")
    stripped = path.removesuffix("/") if allow_dir else path
    normalized = PurePosixPath(stripped)
    bad_chars = any(marker in path for marker in ("\\", "\0", "::"))
    if bad_chars or normalized.is_absolute() or ".." in normalized.parts:
        raise RuleError(f"{label}: invalid repository path {path!r}")
    if normalized.as_posix() != stripped or path in {".", "./", ""}:
        raise RuleError(f"{label}: non-canonical path {path!r}")
    if path.endswith("/") and not allow_dir:
        raise RuleError(f"{label}: directory path not allowed here: {path!r}")
    return path


def _is_js_test_file(path: str) -> bool:
    return path.endswith(JS_TEST_SUFFIXES) and not path.endswith("/")


def _validate_entry_list(
    value: Any,
    label: str,
    repo_paths: set[str] | None,
    *,
    is_tests: bool,
) -> list[str]:
    if not isinstance(value, list) or not value:
        raise RuleError(f"{label}: expected a nonempty list")
    seen: set[str] = set()
    validated: list[str] = []
    for item in value:
        path = _validate_canonical_path(item, label, allow_dir=not is_tests)
        if path in seen:
            raise RuleError(f"{label}: duplicate entry {path!r}")
        seen.add(path)
        if is_tests and not _is_js_test_file(path):
            raise RuleError(f"{label}: expected a JS test file ({', '.join(JS_TEST_SUFFIXES)}), got {path!r}")
        if repo_paths is not None:
            if not any(_matches_pattern(candidate, path) for candidate in repo_paths):
                raise RuleError(f"{label}: no matching file for {path!r}")
        validated.append(path)
    return validated


def parse_fe_rules(content: str, repo_paths: set[str] | None = None) -> dict[str, Any]:
    """Parse and validate frontend test selection rules JSON."""
    raw = json.loads(content, object_pairs_hook=_unique_fields)
    if not isinstance(raw, dict):
        raise RuleError("expected a JSON object")
    if set(raw.keys()) != {"version", "groups"}:
        raise RuleError("expected top-level fields ['groups', 'version']")
    if raw.get("version") != 1:
        raise RuleError(f"unsupported rules version: {raw.get('version')!r}")
    groups = raw.get("groups")
    if not isinstance(groups, dict) or not groups:
        raise RuleError("groups: expected a nonempty mapping")
    parsed_groups: dict[str, dict[str, Any]] = {}
    for name, group in groups.items():
        if not isinstance(name, str) or not name.strip():
            raise RuleError("groups: empty group name")
        label = f"groups.{name}"
        if not isinstance(group, dict) or set(group.keys()) != {"tier", "sources", "tests"}:
            raise RuleError(f"{label}: expected fields ['sources', 'tests', 'tier']")
        tier = group.get("tier")
        if tier not in VALID_TIERS:
            raise RuleError(f"{label}.tier: expected one of {VALID_TIERS}, got {tier!r}")
        sources = _validate_entry_list(group.get("sources"), f"{label}.sources", repo_paths, is_tests=False)
        tests = _validate_entry_list(group.get("tests"), f"{label}.tests", repo_paths, is_tests=True)
        parsed_groups[name] = {"tier": tier, "sources": sources, "tests": tests}
    return {"version": 1, "groups": parsed_groups}


def repo_inventory(root: Path) -> set[str]:
    """List regular tracked and unignored untracked repository files."""
    raw = selection_common.run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    inventory: set[str] = set()
    for path in selection_common.split_nul(raw):
        full = root / path
        if full.is_file() and not full.is_symlink():
            inventory.add(path)
    return inventory


def load_fe_rules(root: Path, repo_paths: set[str] | None = None) -> dict[str, Any]:
    """Load and validate scripts/fe_selection.json from root."""
    rules_path = root / FE_RULES_REL
    if not rules_path.is_file() or rules_path.is_symlink():
        raise RuleError(f"{FE_RULES_REL}: expected a regular repository file")
    try:
        return parse_fe_rules(rules_path.read_text(encoding="utf-8"), repo_paths)
    except (OSError, ValueError) as exc:
        raise RuleError(f"{FE_RULES_REL}: {exc}") from exc


def changes_for(root: Path, base: str | None, head: str | None) -> list[tuple[str, str]]:
    """Collect (status, path) changes from local workspace or git revision range."""
    if head is None:
        raw = selection_common.run_git(root, "diff", "--name-status", "-z", "-M", "--no-ext-diff", "HEAD", "--")
        changes = selection_common.parse_name_status_records(raw, keep_copy_source=True)
        untracked = selection_common.run_git(root, "ls-files", "-z", "--others", "--exclude-standard")
        changes.extend(("A", path) for path in selection_common.split_nul(untracked))
        return changes
    resolved_base = selection_common.git_resolve(root, base or "HEAD")
    raw = selection_common.run_git(
        root,
        "diff",
        "--name-status",
        "-z",
        "-M",
        "--no-ext-diff",
        resolved_base,
        head,
        "--",
    )
    return selection_common.parse_name_status_records(raw, keep_copy_source=True)


def _is_frontend_watch_path(path: str) -> bool:
    if any(path.startswith(prefix) for prefix in FE_WATCH_PREFIXES):
        return True
    return path.startswith("plugins/rsi-lab/") and path.endswith(FE_WATCH_SUFFIXES)


def _group_matches_tier(group_tier: str, selected_tier: str) -> bool:
    return selected_tier == "all" or group_tier == selected_tier


def plan_fe_tests(
    changes: Sequence[tuple[str, str]],
    rules: dict[str, Any],
    *,
    tier: str = "all",
    select_all: bool = False,
) -> FePlan:
    """Compute impacted frontend test files for a change set or full run."""
    groups: dict[str, dict[str, Any]] = rules.get("groups", {})
    matched_groups: dict[str, list[str]] = {}
    tiers_by_target: dict[str, str] = {}
    unmatched_fe: set[str] = set()

    infra_changed = any(
        path in {FE_RULES_REL, FE_SELECTOR_REL, COMMON_SELECTOR_REL}
        for _, path in changes
    )
    if select_all or infra_changed:
        for name, group in sorted(groups.items()):
            group_tier = group.get("tier", "unit")
            if not _group_matches_tier(group_tier, tier):
                continue
            reason = "all" if select_all else "fe-selection-infra"
            for test_path in group.get("tests", []):
                tiers_by_target[test_path] = group_tier
                matched_groups.setdefault(name, []).append(reason)
        targets = sorted(tiers_by_target)
        return FePlan(targets=targets, matched_groups=matched_groups, tiers_by_target=tiers_by_target)

    for status, path in changes:
        if status == "D":
            continue
        hit_any = False
        for name, group in sorted(groups.items()):
            group_tier = group.get("tier", "unit")
            patterns = (*group.get("sources", []), *group.get("tests", []))
            if not any(_matches_pattern(path, pattern) for pattern in patterns):
                continue
            hit_any = True
            if not _group_matches_tier(group_tier, tier):
                continue
            matched_groups.setdefault(name, []).append(path)
            for test_path in group.get("tests", []):
                tiers_by_target[test_path] = group_tier
        if not hit_any and _is_frontend_watch_path(path):
            unmatched_fe.add(path)

    for name in list(matched_groups):
        matched_groups[name] = sorted(set(matched_groups.get(name, [])))

    return FePlan(
        targets=sorted(tiers_by_target),
        matched_groups=matched_groups,
        tiers_by_target=tiers_by_target,
        unmatched_fe=sorted(unmatched_fe),
    )


def _current_commit_label(root: Path) -> str:
    try:
        sha = selection_common.git_resolve(root, "HEAD")
    except subprocess.CalledProcessError:
        return "working-tree"
    status = subprocess.run(
        [selection_common.git_executable(), "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return "working-tree" if status.stdout.strip() else sha[:12]


def _render_report(commit_label: str, rows: list[tuple[str, str, str, str]]) -> str:
    lines = [
        f"FE Commit: `{commit_label}`",
        "",
        "| Test File | Tier | Result | Duration |",
        "| --- | --- | --- | --- |",
    ]
    for target, tier, result, duration in rows:
        lines.append(f"| `{target}` | {tier} | {result} | {duration} |")
    return "\n".join(lines)


def run_fe_tests(
    root: Path,
    plan: FePlan,
    *,
    report: bool = False,
    node: str | None = None,
    has_playwright: bool | None = None,
    browser: str | None = None,
) -> int:
    """Execute planned frontend JS tests using `node --test`; fail closed when prerequisites are missing."""
    if not plan.targets:
        OUT_LOG.info("No frontend tests selected.")
        return 0
    executable = node if node is not None else find_node()
    if not executable:
        LOG.error(
            "FE_NODE_MISSING 未检测到 node，无法执行前端测试（%s）；请安装 Node.js 或设置 CORSI_NODE_BIN",
            ", ".join(plan.targets),
        )
        return 1

    has_browser_targets = any(plan.tiers_by_target.get(target) == "browser" for target in plan.targets)
    if has_browser_targets:
        prereq_errors = _check_browser_prereqs(root, has_playwright=has_playwright, browser=browser)
        if prereq_errors:
            for message in prereq_errors:
                LOG.error("%s", message)
            return 1

    run_env = dict(os.environ)
    if has_browser_targets and not run_env.get("CORSI_PYTHON_BIN"):
        run_env["CORSI_PYTHON_BIN"] = sys.executable

    if not report:
        result = subprocess.run([executable, "--test", *plan.targets], cwd=root, env=run_env, check=False)
        return result.returncode

    rows: list[tuple[str, str, str, str]] = []
    overall_rc = 0
    for target in plan.targets:
        started = perf_counter()
        result = subprocess.run([executable, "--test", target], cwd=root, env=run_env, check=False)
        elapsed = perf_counter() - started
        tier = plan.tiers_by_target.get(target, "unit")
        outcome = "passed" if result.returncode == 0 else f"failed (exit={result.returncode})"
        rows.append((target, tier, outcome, f"{elapsed:.2f}s"))
        if result.returncode != 0:
            overall_rc = result.returncode
    OUT_LOG.info("%s", _render_report(_current_commit_label(root), rows))
    return overall_rc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preview", action="store_true", help="preview selected frontend tests")
    modes.add_argument("--run", action="store_true", help="execute selected frontend tests via node --test")
    modes.add_argument("--check-rules", action="store_true", help="validate scripts/fe_selection.json")
    parser.add_argument("--base", help="comparison baseline git ref")
    parser.add_argument("--head", help="target git ref (must match paired --base)")
    parser.add_argument("--tier", choices=("all", *VALID_TIERS), default=None, help="filter test tier")
    parser.add_argument("--all", dest="select_all", action="store_true", help="select all registered JS test suites")
    parser.add_argument("--json", dest="as_json", action="store_true", help="emit JSON plan in --preview mode")
    parser.add_argument("--report", action="store_true", help="emit Markdown summary table in --run mode")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for local frontend test selection and execution."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if (args.base is None) != (args.head is None):
        parser.error("--base and --head must be paired")
    if args.as_json and not args.preview:
        parser.error("--json requires --preview")
    if args.report and not args.run:
        parser.error("--report requires --run")

    try:
        paths = repo_inventory(ROOT)
        rules = load_fe_rules(ROOT, paths)
    except RuleError as exc:
        LOG.error("FE rule validation failed: %s", exc)
        return RULE_FAILURE
    except subprocess.CalledProcessError as exc:
        LOG.error("Git error: %s", exc.stderr.decode(errors="replace").strip())
        return 2

    if args.check_rules:
        OUT_LOG.info("FE selection rules valid")
        return 0

    try:
        changes = [] if args.select_all else changes_for(ROOT, args.base, args.head)
    except subprocess.CalledProcessError as exc:
        LOG.error("Git diff error: %s", exc.stderr.decode(errors="replace").strip())
        return 2

    effective_tier = args.tier if args.tier is not None else "all"
    plan = plan_fe_tests(changes, rules, tier=effective_tier, select_all=args.select_all)
    if args.preview:
        if args.as_json:
            payload = {
                "targets": plan.targets,
                "matched_groups": plan.matched_groups,
                "tiers": plan.tiers_by_target,
                "unmatched_fe": plan.unmatched_fe,
            }
            OUT_LOG.info("%s", json.dumps(payload, ensure_ascii=False))
        else:
            OUT_LOG.info("Frontend targets (%d): %r", len(plan.targets), plan.targets)
            for name, reasons in sorted(plan.matched_groups.items()):
                OUT_LOG.info("  group %s <- %s", name, ", ".join(reasons))
            for unmatched in plan.unmatched_fe:
                OUT_LOG.info("No FE association: %s", unmatched)
        return 0

    if args.tier is None:
        browser_targets = [target for target in plan.targets if plan.tiers_by_target.get(target) == "browser"]
        if browser_targets:
            default_targets = [target for target in plan.targets if plan.tiers_by_target.get(target) != "browser"]
            default_tiers = {target: plan.tiers_by_target[target] for target in default_targets}
            OUT_LOG.info(
                "Note: browser smoke test(s) also matched (%s); run `npm run test:browser` "
                "or `scripts/select_fe.py --run --tier browser` to execute them.",
                ", ".join(browser_targets),
            )
            plan = FePlan(
                targets=default_targets,
                matched_groups=plan.matched_groups,
                tiers_by_target=default_tiers,
                unmatched_fe=plan.unmatched_fe,
            )

    for unmatched in plan.unmatched_fe:
        LOG.warning("No FE association: %s", unmatched)
    return run_fe_tests(ROOT, plan, report=args.report)


if __name__ == "__main__":
    OUT_LOG.setLevel(logging.INFO)
    OUT_LOG.addHandler(logging.StreamHandler(sys.stdout))
    OUT_LOG.propagate = False
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
