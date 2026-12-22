#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select scoped system tests, generate plain PR ST reports, and verify PR coverage."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import html as html_lib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    import _selection_common as selection_common
except ModuleNotFoundError:
    from scripts import _selection_common as selection_common

LOG = logging.getLogger(__name__)
OUT_LOG = logging.getLogger(f"{__name__}.stdout")
ROOT = Path(__file__).resolve().parent.parent
ST_RULES_REL = "scripts/st_selection.json"
UT_RULES_REL = "scripts/ut_selection.json"
DEFAULT_ST_CACHE_REL = ".cache/validation/st_cache.json"
_ST_CACHE_VERSION = 1
ST_PREFIX = "tests/system_tests/"
RULE_FAILURE = 7
TOKEN_PLACEHOLDERS = frozenset({"<token>", "replace-me", "replace-with-your-token", "your-token"})
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ST_COMMIT_RE = re.compile(r"ST\s+Commit\s*:\s*`?([0-9a-fA-F]{7,40}|working-tree)`?", re.IGNORECASE)
_RESULT_TOKEN_RE = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped)", re.IGNORECASE)
_SHARED_ST_INFRA_FILES = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "pytest.ini",
        ".pytest.ini",
        "setup.cfg",
        "tox.ini",
        "conftest.py",
        "tests/conftest.py",
        "tests/system_tests/conftest.py",
        ST_RULES_REL,
        "scripts/select_st.py",
        "scripts/_selection_common.py",
    }
)
_SHARED_ST_INFRA_PREFIXES = (
    "tests/support/",
    "tests/fixtures/",
    "tests/plugins/",
    "tests/cassettes/",
    "src/corsi/kernel/",
    "src/corsi/substrate/",
    "src/corsi/contracts/",
    "src/corsi/orchestration/",
)
_DEFAULT_SKIP_LIVE_REASON = (
    "local live_env skipped (run with --include-live if Docker/Node/Linux env is available)"
)

_ST_BATCH_RUNNER = """
import json
import pytest
import sys

class Recorder:
    def __init__(self):
        self.counts = {}

    def _entry(self, rel):
        return self.counts.setdefault(rel, {"passed": 0, "failed": 0, "errors": 0, "skipped": 0})

    def pytest_collectreport(self, report):
        if report.failed and report.nodeid:
            rel = report.nodeid.split("::", 1)[0]
            self._entry(rel)["errors"] += 1

    def pytest_runtest_logreport(self, report):
        rel = report.nodeid.split("::", 1)[0]
        entry = self._entry(rel)
        if report.when == "call":
            if report.passed:
                entry["passed"] += 1
            elif report.failed:
                entry["failed"] += 1
            elif report.skipped:
                entry["skipped"] += 1
        elif report.when == "setup":
            if report.failed:
                entry["errors"] += 1
            elif report.skipped:
                entry["skipped"] += 1
        elif report.when == "teardown" and report.failed:
            entry["errors"] += 1

rec = Recorder()
rc = pytest.main(sys.argv[2:], plugins=[rec])
with open(sys.argv[1], "w", encoding="utf-8") as output:
    json.dump({"rc": rc, "by_file": rec.counts}, output)
sys.exit(rc)
"""

_ST_MARKER_COLLECTOR = """
import json
import pytest
import sys

class Collector:
    def pytest_collection_finish(self, session):
        by_file = {}
        by_node = {}
        for item in session.items:
            rel = item.nodeid.split("::", 1)[0]
            entry = by_file.setdefault(rel, {"replay_e2e": 0, "live_env": 0, "total": 0})
            entry["total"] += 1
            markers = []
            for marker in ("replay_e2e", "live_env"):
                if item.get_closest_marker(marker) is not None:
                    entry[marker] += 1
                    markers.append(marker)
            by_node[item.nodeid] = markers
        with open(sys.argv[1], "w", encoding="utf-8") as output:
            json.dump({"by_file": by_file, "by_node": by_node}, output)

sys.exit(pytest.main(["-o", "addopts=", "--collect-only", "-q", *sys.argv[2:]], plugins=[Collector()]))
"""


class RuleError(ValueError):
    """Raised when scripts/st_selection.json violates schema or repository invariants."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


@dataclass(frozen=True)
class ChangedEntry:
    """Single changed repository path from local Git or GitCode PR diff."""

    status: str
    path: str


@dataclass
class StPlan:
    """Scoped ST execution and verification plan for a change set."""

    relevant_paths: list[str]
    replay_e2e: list[str]
    replay_e2e_local: list[str]
    ci_covered: list[str]
    live_env: list[str]
    matched_groups: dict[str, list[str]] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    exempt: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    """Verification outcome for a PR body ST report against an StPlan."""

    ok: bool
    errors: list[str]
    warnings: list[str]
    skipped_live_env: list[str]
    plan: StPlan
    recorded_commit: str | None = None


git_executable = selection_common.git_executable
run_git = selection_common.run_git
_split_nul = selection_common.split_nul
git_resolve = selection_common.git_resolve
_parse_name_status_records = selection_common.parse_name_status_records


def is_st_test_file(path: str) -> bool:
    """Return True if path is a pytest file under tests/system_tests/."""
    return selection_common.is_test_file(path, ST_PREFIX)


def _matches_pattern(path: str, pattern: str) -> bool:
    return path.startswith(pattern) if pattern.endswith("/") else path == pattern


def _glob_parts_match(parts: tuple[str, ...], pat_parts: tuple[str, ...]) -> bool:
    if not pat_parts:
        return not parts
    head, tail = pat_parts[0], pat_parts[1:]
    if head == "**":
        return _glob_parts_match(parts, tail) or (bool(parts) and _glob_parts_match(parts[1:], pat_parts))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], head) and _glob_parts_match(parts[1:], tail)


def _matches_exempt_pattern(path: str, pattern: str) -> bool:
    return _glob_parts_match(PurePosixPath(path).parts, tuple(pattern.split("/")))


def _validate_exempt_patterns(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise RuleError("exempt_patterns: expected a list")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item:
            raise RuleError(f"exempt_patterns: expected non-empty pattern string, got {item!r}")
        if any(ch in item for ch in ("\\", "\0", "::")) or item == ".":
            raise RuleError(f"exempt_patterns: invalid repository pattern {item!r}")
        segments = item.split("/")
        if "" in segments or ".." in segments:
            raise RuleError(f"exempt_patterns: invalid repository pattern {item!r}")
        if item in seen:
            raise RuleError(f"exempt_patterns: duplicate entry {item!r}")
        seen.add(item)
    return list(value)


def _pattern_specificity(pattern: str) -> tuple[int, int]:
    return (0, len(pattern)) if pattern.endswith("/") else (1, len(pattern))


def _validate_canonical_path(path: str, label: str, *, allow_dir: bool) -> None:
    if not isinstance(path, str) or not path:
        raise RuleError(f"{label}: expected non-empty path string, got {path!r}")
    stripped = path.removesuffix("/") if allow_dir else path
    normalized = PurePosixPath(stripped)
    bad_chars = any(ch in path for ch in ("\\", "\0", "::"))
    if bad_chars or normalized.is_absolute() or ".." in normalized.parts:
        raise RuleError(f"{label}: invalid repository path {path!r}")
    if normalized.as_posix() != stripped or path in {".", "./", ""}:
        raise RuleError(f"{label}: non-canonical path {path!r}")
    if path.endswith("/") and not allow_dir:
        raise RuleError(f"{label}: directory path not allowed here: {path!r}")


def _validate_entry_list(
    value: Any,
    label: str,
    repo_paths: set[str] | None,
    *,
    allow_dir: bool,
    allow_empty: bool,
    must_be_st: bool = False,
) -> list[str]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise RuleError(f"{label}: expected {'a list' if allow_empty else 'a non-empty list'}")
    seen: set[str] = set()
    for item in value:
        _validate_canonical_path(item, label, allow_dir=allow_dir)
        if item in seen:
            raise RuleError(f"{label}: duplicate entry {item!r}")
        seen.add(item)
        if must_be_st and not is_st_test_file(item):
            raise RuleError(f"{label}: expected an ST test file under {ST_PREFIX}, got {item!r}")
        if repo_paths is not None and not any(_matches_pattern(candidate, item) for candidate in repo_paths):
            raise RuleError(f"{label}: no matching repository path for {item!r}")
    return list(value)


def _validate_ci_smoke_list(value: Any, repo_paths: set[str] | None) -> list[str]:
    if not isinstance(value, list):
        raise RuleError("ci_smoke: expected a list")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item:
            raise RuleError(f"ci_smoke: invalid entry {item!r}")
        if item in seen:
            raise RuleError(f"ci_smoke: duplicate entry {item!r}")
        seen.add(item)
        if "" in item.split("::"):
            raise RuleError(f"ci_smoke: invalid pytest node syntax {item!r}")
        file_part = item.partition("::")[0]
        _validate_canonical_path(file_part, "ci_smoke", allow_dir=False)
        if not is_st_test_file(file_part):
            raise RuleError(f"ci_smoke: expected an ST file or node under {ST_PREFIX}, got {item!r}")
        if repo_paths is not None and file_part not in repo_paths:
            raise RuleError(f"ci_smoke: no matching repository file for {item!r}")
    return list(value)


def parse_st_rules(content: str, repo_paths: set[str] | None = None) -> dict[str, Any]:
    """Parse and validate ST selection JSON rules."""
    rules = json.loads(content)
    required_top = {"version", "exempt_prefixes", "exempt_files", "groups"}
    allowed_top = required_top | {"ci_smoke", "exempt_patterns"}
    if not isinstance(rules, dict) or not (required_top <= rules.keys() <= allowed_top):
        raise RuleError(f"{ST_RULES_REL}: expected top-level fields {sorted(allowed_top)}")
    if rules["version"] != 1:
        raise RuleError(f"{ST_RULES_REL}: expected version=1, got {rules['version']!r}")
    if "ci_smoke" in rules:
        rules["ci_smoke"] = _validate_ci_smoke_list(rules["ci_smoke"], repo_paths)
    else:
        rules["ci_smoke"] = []
    if "exempt_patterns" in rules:
        rules["exempt_patterns"] = _validate_exempt_patterns(rules["exempt_patterns"])
    else:
        rules["exempt_patterns"] = []
    exempt_prefixes = _validate_entry_list(
        rules["exempt_prefixes"], "exempt_prefixes", None, allow_dir=True, allow_empty=False
    )
    for prefix in exempt_prefixes:
        if not prefix.endswith("/"):
            raise RuleError(f"exempt_prefixes: entries must end with '/': {prefix!r}")
    _validate_entry_list(rules["exempt_files"], "exempt_files", None, allow_dir=False, allow_empty=True)
    groups = rules["groups"]
    if not isinstance(groups, dict) or not groups:
        raise RuleError("groups: expected a non-empty mapping")
    expected_group_keys = {"sources", "replay_e2e", "live_env"}
    for name, group in groups.items():
        if not isinstance(name, str) or not name.strip():
            raise RuleError("groups: empty group name")
        label = f"groups.{name}"
        if not isinstance(group, dict) or group.keys() != expected_group_keys:
            raise RuleError(f"{label}: expected fields {sorted(expected_group_keys)}")
        _validate_entry_list(group["sources"], f"{label}.sources", repo_paths, allow_dir=True, allow_empty=False)
        replay = _validate_entry_list(
            group["replay_e2e"], f"{label}.replay_e2e", repo_paths, allow_dir=False, allow_empty=True, must_be_st=True
        )
        live = _validate_entry_list(
            group["live_env"], f"{label}.live_env", repo_paths, allow_dir=False, allow_empty=True, must_be_st=True
        )
        if not replay and not live:
            raise RuleError(f"{label}: group must declare at least one replay_e2e or live_env target")
    return rules


def load_st_rules(root: Path, repo_paths: set[str] | None = None) -> dict[str, Any]:
    """Load and validate scripts/st_selection.json from root."""
    rules_path = root / ST_RULES_REL
    if not rules_path.is_file():
        raise RuleError(f"{ST_RULES_REL}: file not found")
    try:
        return parse_st_rules(rules_path.read_text(encoding="utf-8"), repo_paths=repo_paths)
    except (OSError, ValueError) as exc:
        if isinstance(exc, RuleError):
            raise
        raise RuleError(f"{ST_RULES_REL}: {exc}") from exc


def load_ci_smoke_files(root: Path, rules: dict[str, Any] | None = None) -> set[str]:
    """Return full-file ST targets covered by PR CI smoke."""
    if rules is not None and "ci_smoke" in rules:
        return {item for item in rules["ci_smoke"] if isinstance(item, str) and "::" not in item}

    st_path = root / ST_RULES_REL
    if st_path.is_file():
        try:
            st_data = json.loads(st_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st_data = {}
        if isinstance(st_data, dict):
            ci_smoke = st_data.get("ci_smoke")
            if isinstance(ci_smoke, list):
                return {item for item in ci_smoke if isinstance(item, str) and "::" not in item}

    ut_path = root / UT_RULES_REL
    if not ut_path.is_file():
        return set()
    try:
        data = json.loads(ut_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    entries = data.get("replay_e2e")
    if not isinstance(entries, list):
        return set()
    return {item for item in entries if isinstance(item, str) and "::" not in item}


def repo_inventory(root: Path) -> set[str]:
    """Return tracked and non-ignored untracked file paths in root."""
    paths = _split_nul(run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    return {path for path in paths if (root / path).is_file()}


def _deduplicate_st_targets(targets: Sequence[str]) -> list[str]:
    unique = set(targets)
    files = {target for target in unique if "::" not in target}
    return sorted(
        target for target in unique if "::" not in target or target.partition("::")[0] not in files
    )


def _node_matches(nodeid: str, target: str) -> bool:
    if "::" not in target:
        return nodeid.partition("::")[0] == target
    return nodeid == target or nodeid.startswith((target + "[", target + "::"))


def check_st_collection(root: Path, rules: dict[str, Any]) -> None:
    """Verify every declared ST target collects >= 1 test with its declared tier marker."""
    replay_targets: set[str] = set()
    live_targets: set[str] = set()
    smoke_targets: list[str] = list(rules.get("ci_smoke", []))
    for group in rules["groups"].values():
        replay_targets.update(group["replay_e2e"])
        live_targets.update(group["live_env"])
    all_targets = _deduplicate_st_targets([*replay_targets, *live_targets, *smoke_targets])
    if not all_targets:
        return
    with tempfile.TemporaryDirectory(prefix="corsi-st-rules-") as tmp:
        report = Path(tmp) / "collection.json"
        proc = subprocess.run(
            [sys.executable, "-c", _ST_MARKER_COLLECTOR, str(report), *all_targets],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not report.exists():
            raise RuleError(f"pytest collection failed (exit={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        payload = json.loads(report.read_text(encoding="utf-8"))
    counts = payload.get("by_file", {})
    by_node = payload.get("by_node", {})
    problems: list[str] = []
    for target in sorted(replay_targets):
        if counts.get(target, {}).get("replay_e2e", 0) < 1:
            problems.append(f"{target}: expected >= 1 collected replay_e2e item")
    for target in sorted(live_targets):
        if counts.get(target, {}).get("live_env", 0) < 1:
            problems.append(f"{target}: expected >= 1 collected live_env item")
    for target in smoke_targets:
        matched = {node: markers for node, markers in by_node.items() if _node_matches(node, target)}
        if not matched:
            problems.append(f"ci_smoke: {target} collected 0 items")
        elif not all("replay_e2e" in markers for markers in matched.values()):
            problems.append(f"ci_smoke: {target} contains items without replay_e2e marker")
    if problems:
        raise RuleError("\n".join(problems))


def _is_exempt(path: str, rules: dict[str, Any]) -> bool:
    if path in rules["exempt_files"]:
        return True
    if any(path.startswith(prefix) for prefix in rules["exempt_prefixes"]):
        return True
    return any(_matches_exempt_pattern(path, pattern) for pattern in rules.get("exempt_patterns", ()))


def _inspect_st_file_tiers(root: Path, path: str, rules: dict[str, Any]) -> set[str]:
    """Determine declared ST tier(s) for a changed system test file."""
    file_path = root / path
    if file_path.is_file():
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=path)
            found = {
                node.attr
                for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr in {"replay_e2e", "live_env"}
            }
            if found:
                return found
        except (OSError, SyntaxError, UnicodeDecodeError):
            pass
    inferred: set[str] = set()
    for group in rules["groups"].values():
        if path in group["replay_e2e"]:
            inferred.add("replay_e2e")
        if path in group["live_env"]:
            inferred.add("live_env")
    return inferred or {"replay_e2e"}


def _match_groups_for_path(path: str, groups: dict[str, dict[str, Any]]) -> list[str]:
    """Return group names matching path with maximum prefix specificity."""
    scored: list[tuple[tuple[int, int], str]] = []
    for name, group in groups.items():
        specs = [_pattern_specificity(pat) for pat in group["sources"] if _matches_pattern(path, pat)]
        if specs:
            scored.append((max(specs), name))
    if not scored:
        return []
    best = max(spec for spec, _ in scored)
    return sorted(name for spec, name in scored if spec == best)


def build_st_plan(
    root: Path,
    changes: list[ChangedEntry],
    rules: dict[str, Any],
    *,
    ci_smoke_files: set[str] | None = None,
) -> StPlan:
    """Map changed entries to minimal scoped replay_e2e and live_env ST targets."""
    ci_smoke = load_ci_smoke_files(root, rules) if ci_smoke_files is None else ci_smoke_files
    deduped: dict[str, ChangedEntry] = {entry.path: entry for entry in changes}
    relevant: list[ChangedEntry] = []
    exempt: list[str] = []
    unmapped: list[str] = []
    matched_groups: dict[str, set[str]] = {}
    replay_set: set[str] = set()
    live_set: set[str] = set()

    for path in sorted(deduped):
        entry = deduped[path]
        if _is_exempt(path, rules) or (path.startswith(ST_PREFIX) and path.endswith("/__init__.py")):
            exempt.append(path)
            continue
        relevant.append(entry)
        if _collect_direct_st_targets(root, entry, rules, replay_set, live_set):
            continue
        groups = _match_groups_for_path(path, rules["groups"])
        if not groups:
            unmapped.append(path)
            continue
        for group_name in groups:
            matched_groups.setdefault(group_name, set()).add(path)
            group = rules["groups"][group_name]
            replay_set.update(group["replay_e2e"])
            live_set.update(group["live_env"])

    all_replay = sorted(replay_set)
    ci_covered = sorted(target for target in all_replay if target in ci_smoke)
    replay_local = sorted(target for target in all_replay if target not in ci_smoke)
    return StPlan(
        relevant_paths=[entry.path for entry in relevant],
        replay_e2e=all_replay,
        replay_e2e_local=replay_local,
        ci_covered=ci_covered,
        live_env=sorted(live_set),
        matched_groups={k: sorted(v) for k, v in sorted(matched_groups.items())},
        unmapped=sorted(unmapped),
        exempt=sorted(exempt),
    )


def _collect_direct_st_targets(
    root: Path,
    entry: ChangedEntry,
    rules: dict[str, Any],
    replay_set: set[str],
    live_set: set[str],
) -> bool:
    path = entry.path
    if is_st_test_file(path):
        if entry.status != "D":
            _add_target_tiers(root, path, rules, replay_set, live_set)
        return True
    if path.startswith(ST_PREFIX) and entry.status != "D":
        parent_rel = PurePosixPath(path).parent.as_posix()
        siblings = [
            f"{parent_rel}/{child.name}"
            for child in sorted((root / parent_rel).glob("test_*.py"))
            if is_st_test_file(f"{parent_rel}/{child.name}")
        ]
        if siblings:
            for sibling in siblings:
                _add_target_tiers(root, sibling, rules, replay_set, live_set)
            return True
    return False


def _add_target_tiers(
    root: Path,
    path: str,
    rules: dict[str, Any],
    replay_set: set[str],
    live_set: set[str],
) -> None:
    tiers = _inspect_st_file_tiers(root, path, rules)
    if "replay_e2e" in tiers:
        replay_set.add(path)
    if "live_env" in tiers:
        live_set.add(path)


def _merge_base_or_ref(root: Path, base_sha: str, target_sha: str) -> str:
    try:
        return run_git(root, "merge-base", base_sha, target_sha).decode().strip()
    except subprocess.CalledProcessError:
        return base_sha


def collect_local_changes(
    root: Path,
    base: str | None = None,
    head: str | None = None,
) -> tuple[list[ChangedEntry], str]:
    """Collect local Git changed entries and head SHA label."""
    if head is not None:
        if base is None:
            raise ValueError("--head requires --base")
        base_sha = git_resolve(root, base)
        head_sha = git_resolve(root, head)
        diff_base = _merge_base_or_ref(root, base_sha, head_sha)
        pairs = _parse_name_status_records(
            run_git(root, "diff", "--name-status", "-z", "-M", "--no-ext-diff", diff_base, head_sha, "--")
        )
        entries = [ChangedEntry(status=status, path=path) for status, path in pairs]
        return entries, head_sha

    diff_target = (
        _merge_base_or_ref(root, git_resolve(root, base), git_resolve(root, "HEAD"))
        if base is not None
        else "HEAD"
    )
    pairs = _parse_name_status_records(
        run_git(root, "diff", "--name-status", "-z", "-M", "--no-ext-diff", diff_target, "--")
    )
    untracked = _split_nul(run_git(root, "ls-files", "-z", "--others", "--exclude-standard"))
    by_path: dict[str, str] = {path: status for status, path in pairs}
    for path in untracked:
        by_path[path] = "A"
    entries = [ChangedEntry(status=status, path=path) for path, status in sorted(by_path.items())]
    dirty = bool(_split_nul(run_git(root, "status", "--porcelain=v1", "-z")))
    head_label = "working-tree" if dirty else git_resolve(root, "HEAD")
    return entries, head_label


def parse_junit_xml(xml_path: Path) -> tuple[int, int, int, int]:
    """Parse pytest JUnit XML into (passed, failed, errors, skipped)."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    tests = sum(int(suite.attrib.get("tests", 0)) for suite in suites)
    failures = sum(int(suite.attrib.get("failures", 0)) for suite in suites)
    errors = sum(int(suite.attrib.get("errors", 0)) for suite in suites)
    skipped = sum(int(suite.attrib.get("skipped", 0)) for suite in suites)
    passed = max(0, tests - failures - errors - skipped)
    return passed, failures, errors, skipped


def _default_local_jobs() -> int:
    return min(8, os.cpu_count() or 1)


def _has_xdist() -> bool:
    return importlib.util.find_spec("xdist") is not None


def _log_batch_failure(
    marker: str,
    jobs: int,
    targets: Sequence[str],
    proc: subprocess.CompletedProcess[str],
) -> None:
    parts = [f"ST batch failed (marker={marker}, jobs={jobs}, exit={proc.returncode}, targets={list(targets)})"]
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if stdout:
        parts.append(f"--- pytest stdout ---\n{stdout}")
    if stderr:
        parts.append(f"--- pytest stderr ---\n{stderr}")
    LOG.error("%s", "\n".join(parts))


def _run_pytest_batch(
    root: Path,
    targets: Sequence[str],
    marker: str,
    jobs: int,
) -> dict[str, dict[str, Any]]:
    if not targets:
        return {}
    env = {**os.environ, "CORSI_REPLAY_MODE": "replay"}
    with tempfile.TemporaryDirectory(prefix="corsi-st-run-") as tmp:
        results_json = Path(tmp) / "results.json"
        cmd = [
            sys.executable,
            "-c",
            _ST_BATCH_RUNNER,
            str(results_json),
            "-o",
            "addopts=",
            "-q",
            "-m",
            marker,
        ]
        if jobs > 1 and _has_xdist():
            cmd.extend(["-n", str(jobs), "--dist=worksteal"])
        cmd.extend(["--", *targets])
        proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False)
        payload = json.loads(results_json.read_text(encoding="utf-8")) if results_json.is_file() else None

    by_file = payload.get("by_file", {}) if isinstance(payload, dict) else {}
    has_results = isinstance(payload, dict)
    records: dict[str, dict[str, Any]] = {}
    for target in targets:
        counts = by_file.get(target) or {}
        passed = int(counts.get("passed", 0))
        failed = int(counts.get("failed", 0))
        errors = int(counts.get("errors", 0)) if has_results else (1 if proc.returncode else 0)
        skipped = int(counts.get("skipped", 0))
        ok = failed == 0 and errors == 0 and passed > 0
        if marker == "replay_e2e":
            ok = ok and skipped == 0
        records[target] = {
            "target": target,
            "status": "passed" if ok else "failed",
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
            "note": "-",
        }
    if proc.returncode != 0 or not has_results or any(item["status"] != "passed" for item in records.values()):
        _log_batch_failure(marker, jobs, targets, proc)
    return records


def _is_shared_st_infra(path: str) -> bool:
    if path in _SHARED_ST_INFRA_FILES or path.startswith(_SHARED_ST_INFRA_PREFIXES):
        return True
    return not path.startswith("tests/unit_tests/") and PurePosixPath(path).name == "conftest.py"


def _is_working_tree_clean_at(root: Path, head_sha: str) -> bool:
    if head_sha == "working-tree":
        return False
    try:
        if selection_common.split_nul(run_git(root, "status", "--porcelain=v1", "-z")):
            return False
        return git_resolve(root, "HEAD") == head_sha
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def _git_tree_entries(root: Path, rev: str) -> list[tuple[str, str, str]]:
    raw = run_git(root, "ls-tree", "-r", "-z", rev)
    entries: list[tuple[str, str, str]] = []
    for item in selection_common.split_nul(raw):
        meta, sep, path = item.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) < 3:
            continue
        entries.append((parts[0], parts[2], path))
    return entries


def _target_source_patterns(target: str, rules: dict[str, Any]) -> list[str]:
    patterns: list[str] = []
    for group in rules["groups"].values():
        if target in group["replay_e2e"] or target in group["live_env"]:
            patterns.extend(group["sources"])
    return patterns


def _is_target_helper(path: str, target: str) -> bool:
    if path == target:
        return True
    parent = PurePosixPath(target).parent.as_posix()
    if parent != "tests/system_tests" and path.startswith(f"{parent}/") and not is_st_test_file(path):
        return True
    return (
        path.startswith(ST_PREFIX)
        and PurePosixPath(path).name == "conftest.py"
        and target.startswith(f"{PurePosixPath(path).parent.as_posix()}/")
    )


def compute_target_fingerprints(
    root: Path,
    targets_by_tier: dict[str, list[str]],
    rules: dict[str, Any],
    *,
    head_sha: str,
) -> dict[str, str]:
    """Compute content SHA-256 fingerprints per ST target from the Git tree at head_sha."""
    if not any(targets_by_tier.values()):
        return {}
    tree_entries = _git_tree_entries(root, head_sha)
    shared_entries = [entry for entry in tree_entries if _is_shared_st_infra(entry[2])]
    py_tag = f"{sys.version_info.major}.{sys.version_info.minor}"
    fingerprints: dict[str, str] = {}

    for tier, targets in targets_by_tier.items():
        for target in targets:
            patterns = _target_source_patterns(target, rules)
            relevant: dict[str, tuple[str, str]] = {
                path: (mode, blob_sha) for mode, blob_sha, path in shared_entries
            }
            for mode, blob_sha, path in tree_entries:
                if _is_target_helper(path, target):
                    relevant[path] = (mode, blob_sha)
                elif not _is_exempt(path, rules) and any(_matches_pattern(path, pat) for pat in patterns):
                    relevant[path] = (mode, blob_sha)
            digest = hashlib.sha256()
            digest.update(f"v{_ST_CACHE_VERSION}\0py={py_tag}\0{tier}\0{target}\n".encode())
            for path in sorted(relevant):
                mode, blob_sha = relevant[path]
                digest.update(f"{mode} {blob_sha} {path}\n".encode())
            fingerprints[f"{tier}::{target}"] = digest.hexdigest()
    return fingerprints


def _load_st_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    if not cache_path.is_file():
        return {}
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != _ST_CACHE_VERSION:
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(key): value for key, value in entries.items() if isinstance(value, dict)}


def _save_st_cache(cache_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    payload = {"version": _ST_CACHE_VERSION, "entries": entries}
    text = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    selection_common.atomic_write_text(cache_path, text)


def _usable_cached_entry(
    entry: dict[str, Any] | None,
    fingerprint: str,
    *,
    require_zero_skipped: bool,
) -> bool:
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
        return False
    passed = entry.get("passed", 0)
    if not isinstance(passed, int) or passed < 1:
        return False
    if entry.get("failed", 0) != 0 or entry.get("errors", 0) != 0:
        return False
    return not (require_zero_skipped and entry.get("skipped", 0) != 0)


def _cached_record(target: str, entry: dict[str, Any], head_sha: str) -> dict[str, Any]:
    cached_commit = str(entry.get("head_sha") or "")
    if not cached_commit:
        note = "cached"
    elif cached_commit == head_sha:
        note = "-"
    else:
        note = f"cached ({cached_commit[:12]})"
    return {
        "target": target,
        "status": "passed",
        "passed": int(entry.get("passed", 0)),
        "failed": 0,
        "errors": 0,
        "skipped": int(entry.get("skipped", 0)),
        "note": note,
    }


def _collect_cached_hits(
    plan: StPlan,
    fingerprints: dict[str, str],
    cache_entries: dict[str, dict[str, Any]],
    *,
    head_sha: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    cached_replay: dict[str, dict[str, Any]] = {}
    for target in plan.replay_e2e_local:
        key = f"replay_e2e::{target}"
        fp = fingerprints.get(key)
        entry = cache_entries.get(key)
        if fp and _usable_cached_entry(entry, fp, require_zero_skipped=True) and entry is not None:
            cached_replay[target] = _cached_record(target, entry, head_sha)

    cached_live: dict[str, dict[str, Any]] = {}
    for target in plan.live_env:
        key = f"live_env::{target}"
        fp = fingerprints.get(key)
        entry = cache_entries.get(key)
        if fp and _usable_cached_entry(entry, fp, require_zero_skipped=False) and entry is not None:
            cached_live[target] = _cached_record(target, entry, head_sha)
    return cached_replay, cached_live


def _update_st_cache_entries(
    cache_entries: dict[str, dict[str, Any]],
    fingerprints: dict[str, str],
    *,
    head_sha: str,
    fresh_replay: dict[str, dict[str, Any]],
    fresh_live: dict[str, dict[str, Any]],
) -> None:
    for tier, records in (("replay_e2e", fresh_replay), ("live_env", fresh_live)):
        for target, record in records.items():
            key = f"{tier}::{target}"
            fp = fingerprints.get(key)
            if not fp:
                continue
            if record.get("status") == "passed":
                cache_entries[key] = {
                    "fingerprint": fp,
                    "head_sha": head_sha,
                    "passed": int(record.get("passed", 0)),
                    "skipped": int(record.get("skipped", 0)),
                }
            else:
                cache_entries.pop(key, None)


def execute_local_st(
    root: Path,
    plan: StPlan,
    *,
    head_sha: str,
    rules: dict[str, Any] | None = None,
    include_live: bool = False,
    skip_live_reason: str = _DEFAULT_SKIP_LIVE_REASON,
    jobs: int | None = None,
    use_cache: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Run required local ST targets with xdist parallelism and content-fingerprint cache."""
    worker_count = _default_local_jobs() if jobs is None else jobs
    if worker_count < 1:
        raise ValueError("jobs must be >= 1")

    cache_path = root / DEFAULT_ST_CACHE_REL
    cache_enabled = False
    if rules is not None:
        if plan.unmapped:
            LOG.info("ST content cache disabled (unmapped changes present): %s", ", ".join(plan.unmapped[:3]))
        elif not _is_working_tree_clean_at(root, head_sha):
            LOG.info("ST content cache disabled (working tree has uncommitted changes or differs from %s).", head_sha)
        else:
            cache_enabled = True

    cache_entries: dict[str, dict[str, Any]] = {}
    fingerprints: dict[str, str] = {}
    cached_replay: dict[str, dict[str, Any]] = {}
    cached_live: dict[str, dict[str, Any]] = {}
    if cache_enabled and rules is not None:
        cache_entries = _load_st_cache(cache_path)
        fingerprints = compute_target_fingerprints(
            root,
            {"replay_e2e": plan.replay_e2e_local, "live_env": plan.live_env},
            rules,
            head_sha=head_sha,
        )
        if use_cache:
            cached_replay, cached_live = _collect_cached_hits(plan, fingerprints, cache_entries, head_sha=head_sha)
            if cached_replay or cached_live:
                LOG.info(
                    "ST cache hits: replay_e2e=%d/%d, live_env=%d/%d.",
                    len(cached_replay),
                    len(plan.replay_e2e_local),
                    len(cached_live),
                    len(plan.live_env),
                )

    replay_to_run = [target for target in plan.replay_e2e_local if target not in cached_replay]
    live_to_run = [target for target in plan.live_env if include_live and target not in cached_live]

    fresh_replay = _run_pytest_batch(root, replay_to_run, "replay_e2e", worker_count)
    fresh_live: dict[str, dict[str, Any]] = {}
    for target in live_to_run:
        fresh_live.update(_run_pytest_batch(root, [target], "live_env", 1))

    if cache_enabled and (fresh_replay or fresh_live):
        _update_st_cache_entries(
            cache_entries,
            fingerprints,
            head_sha=head_sha,
            fresh_replay=fresh_replay,
            fresh_live=fresh_live,
        )
        _save_st_cache(cache_path, cache_entries)

    replay_records: list[dict[str, Any]] = []
    for target in plan.replay_e2e_local:
        record = cached_replay.get(target) or fresh_replay.get(target)
        if record is not None:
            replay_records.append(record)

    live_records: list[dict[str, Any]] = []
    for target in plan.live_env:
        record = cached_live.get(target) or fresh_live.get(target)
        if record is not None:
            live_records.append(record)
        else:
            live_records.append(
                {
                    "target": target,
                    "status": "skipped",
                    "passed": 0,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "note": skip_live_reason,
                }
            )

    payload: dict[str, Any] = {
        "head_sha": head_sha,
        "replay_e2e": replay_records,
        "live_env": live_records,
        "ci_covered": plan.ci_covered,
        "unmapped": plan.unmapped,
    }
    replay_ok = all(item["status"] == "passed" for item in replay_records)
    live_ok = all(item["status"] in {"passed", "skipped"} for item in live_records)
    return payload, replay_ok and live_ok


def _format_result_cell(item: dict[str, Any]) -> str:
    if item.get("status") == "skipped":
        return "skipped"
    passed = int(item.get("passed", 0))
    failed = int(item.get("failed", 0))
    errors = int(item.get("errors", 0))
    skipped = int(item.get("skipped", 0))
    parts: list[str] = []
    if passed:
        parts.append(f"{passed} passed")
    if failed:
        parts.append(f"{failed} failed")
    if errors:
        parts.append(f"{errors} error" if errors == 1 else f"{errors} errors")
    if skipped:
        parts.append(f"{skipped} skipped")
    return ", ".join(parts) if parts else "0 passed"


def render_report_markdown(report_data: dict[str, Any]) -> str:
    """Render plain Markdown ST report with ST Commit line and 4-column table."""
    head_sha = str(report_data.get("head_sha") or "working-tree")
    commit_label = head_sha[:12] if _HEX40_RE.match(head_sha) else head_sha
    replay_items = report_data.get("replay_e2e") or []
    live_items = report_data.get("live_env") or []
    lines = [
        f"ST Commit: `{commit_label}`",
        "",
        "| 类别 | 用例文件 | 结果 | 备注 |",
        "| --- | --- | --- | --- |",
    ]
    for tier, items in (("replay_e2e", replay_items), ("live_env", live_items)):
        for item in items:
            result_text = _format_result_cell(item)
            note = str(item.get("note") or "-").replace("|", "\\|").strip() or "-"
            lines.append(f"| `{tier}` | `{item.get('target', '')}` | `{result_text}` | {note} |")
    if not replay_items and not live_items:
        lines.append("| `-` | `无新增本地 ST 要求` | `passed` | CI 冒烟或豁免范围已覆盖 |")
    ci_covered = report_data.get("ci_covered") or []
    if ci_covered:
        lines.extend(["", "CI 冒烟已覆盖：" + ", ".join(f"`{path}`" for path in ci_covered)])
    return "\n".join(lines)


def _parse_result_cell(text: str) -> dict[str, Any] | None:
    cleaned = text.strip().strip("`").strip()
    if cleaned.lower() == "skipped":
        return {"status": "skipped", "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    matches = list(_RESULT_TOKEN_RE.finditer(cleaned))
    if not matches:
        return None
    leftover = _RESULT_TOKEN_RE.sub("", cleaned).replace(",", "").strip()
    if leftover:
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for match in matches:
        key = match.group(2).lower()
        norm_key = "errors" if key in {"error", "errors"} else key
        counts[norm_key] += int(match.group(1))
    passed_ok = counts["passed"] >= 1 and counts["failed"] == 0 and counts["errors"] == 0
    return {"status": "passed" if passed_ok else "failed", **counts}


def parse_report_from_markdown(body: str) -> tuple[str | None, dict[str, dict[str, dict[str, Any]]], list[str]]:
    """Parse ST Commit SHA and 4-column Markdown table rows from PR body."""
    text = body or ""
    commit_match = _ST_COMMIT_RE.search(text)
    recorded_commit = commit_match.group(1) if commit_match else None
    entries: dict[str, dict[str, dict[str, Any]]] = {"replay_e2e": {}, "live_env": {}}
    parse_errors: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = line.strip("|").split("|", 3)
        if len(cells) < 4:
            continue
        tier = cells[0].strip().strip("`").strip()
        if tier not in entries:
            continue
        target = cells[1].strip().strip("`").strip()
        if not target:
            continue
        parsed_result = _parse_result_cell(cells[2])
        if parsed_result is None:
            parse_errors.append(f"Malformed result cell for {target}: {cells[2].strip()!r}")
            continue
        entries[tier][target] = {
            "target": target,
            "note": cells[3].strip(),
            **parsed_result,
        }
    return recorded_commit, entries, parse_errors


def _verify_replay_entry(target: str, entry: dict[str, Any] | None, errors: list[str]) -> None:
    if entry is None:
        errors.append(f"Missing required replay_e2e ST report for {target}")
        return
    passed = entry.get("passed", 0)
    failed = entry.get("failed", 0)
    err_cnt = entry.get("errors", 0)
    skipped = entry.get("skipped", 0)
    passed_ok = isinstance(passed, int) and passed >= 1
    bad_outcome = entry.get("status") != "passed" or failed != 0 or err_cnt != 0
    if bad_outcome or skipped != 0 or not passed_ok:
        errors.append(
            f"replay_e2e ST failed for {target}: status={entry.get('status')!r}, "
            f"passed={passed!r}, failed={failed!r}, errors={err_cnt!r}, skipped={skipped!r}"
        )


def _verify_live_entry(
    target: str,
    entry: dict[str, Any] | None,
    *,
    strict_live: bool,
    errors: list[str],
    warnings: list[str],
    skipped_live: list[str],
) -> None:
    if entry is None:
        errors.append(f"Missing required live_env ST report for {target}")
        return
    status = entry.get("status")
    if status == "passed":
        passed = entry.get("passed", 0)
        passed_ok = isinstance(passed, int) and passed >= 1
        bad_counts = entry.get("failed", 0) != 0 or entry.get("errors", 0) != 0
        if bad_counts or not passed_ok:
            errors.append(f"live_env ST failed for {target}: {entry!r}")
        return
    if status == "skipped":
        reason = str(entry.get("note") or "").strip()
        if not reason or reason == "-":
            errors.append(f"live_env ST skipped without reason for {target}")
        elif strict_live:
            errors.append(f"live_env ST skipped for {target} under --strict-live ({reason})")
        else:
            skipped_live.append(target)
            warnings.append(f"live_env skipped for {target}: {reason}")
        return
    errors.append(f"live_env ST failed for {target}: status={status!r}")


def _verify_commit_freshness(
    recorded_commit: str | None,
    expected_head_sha: str | None,
    errors: list[str],
) -> None:
    if recorded_commit is None:
        errors.append("PR body is missing ST Commit line")
        return
    if not expected_head_sha:
        return
    if recorded_commit.lower() == "working-tree":
        errors.append("ST report was generated on uncommitted working-tree; commit changes and re-run --run-local")
        return
    if not expected_head_sha.lower().startswith(recorded_commit.lower()):
        errors.append(f"Stale ST report: expected commit {expected_head_sha[:12]}, got {recorded_commit!r}")


def verify_report(
    plan: StPlan,
    body: str,
    *,
    expected_head_sha: str | None = None,
    strict_live: bool = False,
) -> VerificationReport:
    """Verify a PR body's ST table against the computed ST plan and head commit."""
    if not plan.replay_e2e_local and not plan.live_env:
        return VerificationReport(
            ok=True, errors=[], warnings=[], skipped_live_env=[], plan=plan, recorded_commit=None
        )

    recorded_commit, entries_by_tier, parse_errors = parse_report_from_markdown(body)
    errors: list[str] = list(parse_errors)
    warnings: list[str] = []
    skipped_live: list[str] = []

    _verify_commit_freshness(recorded_commit, expected_head_sha, errors)
    for target in plan.replay_e2e_local:
        _verify_replay_entry(target, entries_by_tier["replay_e2e"].get(target), errors)
    for target in plan.live_env:
        _verify_live_entry(
            target,
            entries_by_tier["live_env"].get(target),
            strict_live=strict_live,
            errors=errors,
            warnings=warnings,
            skipped_live=skipped_live,
        )

    return VerificationReport(
        ok=not errors,
        errors=errors,
        warnings=warnings,
        skipped_live_env=skipped_live,
        plan=plan,
        recorded_commit=recorded_commit,
    )


def _read_env_token(env_path: Path) -> str:
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        if sep and key.strip() == "GITCODE_TOKEN" and value.strip():
            return value.strip().strip('"').strip("'")
    return ""


def _main_worktree_root(root: Path) -> Path | None:
    dot_git = root / ".git"
    if not dot_git.is_file():
        return None
    try:
        first_line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first_line.startswith("gitdir:"):
        return None
    gitdir = Path(first_line.removeprefix("gitdir:").strip())
    if not gitdir.is_absolute():
        gitdir = (root / gitdir).resolve()
    commondir = gitdir / "commondir"
    if not commondir.is_file():
        return None
    raw_common = commondir.read_text(encoding="utf-8").strip()
    common_path = Path(raw_common)
    if not common_path.is_absolute():
        common_path = (gitdir / common_path).resolve()
    return common_path.parent if common_path.name == ".git" else None


def resolve_gitcode_token(root: Path, explicit: str | None = None) -> str:
    """Resolve GitCode PAT from --token, GITCODE_TOKEN, or corsi-contribute/.env."""
    candidates = [
        explicit or "",
        os.environ.get("GITCODE_TOKEN", ""),
        _read_env_token(root / ".agents/skills/corsi-contribute/.env"),
    ]
    main_root = _main_worktree_root(root)
    if main_root is not None:
        candidates.append(_read_env_token(main_root / ".agents/skills/corsi-contribute/.env"))
    for raw in candidates:
        token = raw.strip()
        if token and token.lower() not in TOKEN_PLACEHOLDERS:
            return token
    raise ValueError("Missing GITCODE_TOKEN (pass --token, set GITCODE_TOKEN, or configure corsi-contribute/.env)")


def _gitcode_get(api_base: str, path: str, token: str) -> Any:
    url = f"{api_base.rstrip('/')}/{path.lstrip('/')}"
    req = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, method="GET")
    with build_opener(_NoRedirect()).open(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def _gitcode_pages(api_base: str, path: str, token: str) -> list[dict[str, Any]]:
    sep = "&" if "?" in path else "?"
    per_page = 100
    max_pages = 50
    items: list[dict[str, Any]] = []
    previous_batch: list[dict[str, Any]] | None = None
    for page in range(1, max_pages + 1):
        batch = _gitcode_get(api_base, f"{path}{sep}page={page}&per_page={per_page}", token)
        if not isinstance(batch, list):
            raise ValueError(f"Expected list response from GitCode {path}")
        # GitCode may ignore pagination and repeat the same full payload on every page.
        if page > 1 and batch == previous_batch:
            return items
        items.extend(batch)
        if len(batch) != per_page:
            return items
        previous_batch = batch
    raise ValueError(f"GitCode pagination exceeded {max_pages} pages on {path}")


def _normalize_pr_file_status(raw_status: str) -> str:
    mapping = {"added": "A", "modified": "M", "removed": "D", "deleted": "D", "renamed": "R", "copied": "M"}
    return mapping.get(raw_status.lower(), "M")


def _extract_pr_changes(files_payload: list[dict[str, Any]]) -> list[ChangedEntry]:
    entries: list[ChangedEntry] = []
    for item in files_payload:
        filename = item.get("filename") or item.get("new_path") or item.get("path")
        if not isinstance(filename, str) or not filename:
            continue
        status = _normalize_pr_file_status(str(item.get("status") or "modified"))
        entries.append(ChangedEntry(status=status, path=filename))
    return entries


def check_pr_remote(
    root: Path,
    rules: dict[str, Any],
    *,
    repo: str,
    pr_number: int,
    token: str,
    api_base: str = "https://api.gitcode.com/api/v5",
    base: str | None = None,
    head: str | None = None,
    strict_live: bool = False,
) -> VerificationReport:
    """Fetch PR metadata/diff from GitCode API and audit its ST report."""
    owner, _, name = repo.partition("/")
    if not owner or not name:
        raise ValueError(f"Expected --repo owner/repo, got {repo!r}")
    pr_path = f"repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{pr_number}"
    pr_data = _gitcode_get(api_base, pr_path, token)
    body = str(pr_data.get("body") or "")
    head_info = pr_data.get("head") or {}
    pr_head_sha = head_info.get("sha") or head_info.get("id")

    if base is not None or head is not None:
        changes, local_head_sha = collect_local_changes(root, base=base, head=head)
        expected_head = pr_head_sha or local_head_sha
    else:
        files_payload = _gitcode_pages(api_base, f"{pr_path}/files", token)
        changes = _extract_pr_changes(files_payload)
        expected_head = pr_head_sha
    plan = build_st_plan(root, changes, rules)
    return verify_report(plan, body, expected_head_sha=expected_head, strict_live=strict_live)


def _plan_to_dict(plan: StPlan) -> dict[str, Any]:
    return {
        "relevant_paths": plan.relevant_paths,
        "replay_e2e_local": plan.replay_e2e_local,
        "ci_covered": plan.ci_covered,
        "live_env": plan.live_env,
        "matched_groups": plan.matched_groups,
        "unmapped": plan.unmapped,
        "exempt": plan.exempt,
    }


def _report_to_dict(report: VerificationReport) -> dict[str, Any]:
    return {
        "ok": report.ok,
        "errors": report.errors,
        "warnings": report.warnings,
        "skipped_live_env": report.skipped_live_env,
        "recorded_commit": report.recorded_commit,
        "plan": _plan_to_dict(report.plan),
    }


def _configure_cli_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    OUT_LOG.handlers = [handler]
    OUT_LOG.setLevel(logging.INFO)
    OUT_LOG.propagate = False


def _print_plan(plan: StPlan, as_json: bool) -> None:
    if as_json:
        OUT_LOG.info("%s", json.dumps(_plan_to_dict(plan), ensure_ascii=False, indent=2))
        return
    OUT_LOG.info("replay_e2e_local (%d): %s", len(plan.replay_e2e_local), plan.replay_e2e_local)
    OUT_LOG.info("ci_covered (%d): %s", len(plan.ci_covered), plan.ci_covered)
    OUT_LOG.info("live_env (%d): %s", len(plan.live_env), plan.live_env)
    if plan.unmapped:
        OUT_LOG.info("unmapped (%d): %s", len(plan.unmapped), plan.unmapped)


def _print_report(report: VerificationReport, as_json: bool) -> None:
    if as_json:
        OUT_LOG.info("%s", json.dumps(_report_to_dict(report), ensure_ascii=False, indent=2))
        return
    status = "PASS" if report.ok else "FAIL"
    OUT_LOG.info("PR ST audit: %s (recorded_commit=%s)", status, report.recorded_commit or "none")
    for warn in report.warnings:
        OUT_LOG.info("WARN: %s", warn)
    for err in report.errors:
        OUT_LOG.info("ERROR: %s", err)


def render_gate_html(
    title: str,
    *,
    passed: int = 0,
    failed: int = 0,
    errors: int = 0,
    skipped: int = 0,
    details: Sequence[str] = (),
) -> str:
    """Render a standalone HTML report compatible with pytest-html and CI regex gates."""
    escaped_title = html_lib.escape(title)
    body = html_lib.escape("\n".join(details) if details else title)
    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '  <meta charset="utf-8">',
            f"  <title>{escaped_title}</title>",
            "</head>",
            "<body>",
            f"  <h1>{escaped_title}</h1>",
            '  <div class="summary">',
            f'    <span class="passed">{passed} Passed</span>,',
            f'    <span class="skipped">{skipped} Skipped</span>,',
            f'    <span class="failed">{failed} Failed</span>,',
            f'    <span class="error">{errors} Errors</span>',
            "  </div>",
            f"  <pre>{body}</pre>",
            "</body>",
            "</html>",
            "",
        ]
    )


def _write_minimal_junitxml(
    path: Path,
    *,
    name: str,
    failures: Sequence[str] = (),
    errors: Sequence[str] = (),
    skipped: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    suite = ET.Element(
        "testsuite",
        name=name,
        tests="1",
        failures=str(len(failures)),
        errors=str(len(errors)),
        skipped="1" if skipped else "0",
    )
    case = ET.SubElement(suite, "testcase", classname="select_st", name=name)
    for msg in failures:
        node = ET.SubElement(case, "failure", message=msg)
        node.text = msg
    for msg in errors:
        node = ET.SubElement(case, "error", message=msg)
        node.text = msg
    if skipped and not failures and not errors:
        node = ET.SubElement(case, "skipped", message=skipped)
        node.text = skipped
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def _write_gate_artifacts(
    html_path: Path | None,
    xml_path: Path | None,
    *,
    title: str,
    case_name: str,
    passed: int = 0,
    failed: int = 0,
    errors: int = 0,
    skipped: int = 0,
    details: Sequence[str] = (),
    failure_messages: Sequence[str] = (),
    error_messages: Sequence[str] = (),
    skipped_reason: str | None = None,
) -> None:
    if html_path is not None:
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(
            render_gate_html(
                title,
                passed=passed,
                failed=failed,
                errors=errors,
                skipped=skipped,
                details=details,
            ),
            encoding="utf-8",
        )
    if xml_path is not None:
        _write_minimal_junitxml(
            xml_path,
            name=case_name,
            failures=failure_messages,
            errors=error_messages,
            skipped=skipped_reason,
        )


def _run_cassette_check(root: Path) -> tuple[bool, list[str]]:
    verifier = root / "scripts/verify_cassettes.py"
    cassette_dir = root / "tests/cassettes"
    if not verifier.is_file() or not cassette_dir.is_dir():
        return True, []
    proc = subprocess.run(
        [sys.executable, str(verifier), "--check"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    output = [line for line in (proc.stdout + "\n" + proc.stderr).splitlines() if line.strip()]
    return proc.returncode == 0, output


def run_ci_st(
    root: Path,
    *,
    repo: str | None = None,
    owner: str | None = None,
    pr_number: int | None = None,
    token: str | None = None,
    api_base: str = "https://api.gitcode.com/api/v5",
    base: str | None = None,
    head: str | None = None,
    strict_live: bool = False,
    skip_cassettes: bool = False,
    skip_pr_check: bool = False,
    html_path: Path | None = Path("outputs/st_report.html"),
    xml_path: Path | None = None,
    pytest_options: Sequence[str] = (),
) -> int:
    """Execute the PR CI ST workflow: rule/cassette checks, PR ST audit, and ci_smoke tests."""
    try:
        paths = repo_inventory(root)
        rules = load_st_rules(root, repo_paths=paths)
        check_st_collection(root, rules)
    except (RuleError, OSError, subprocess.CalledProcessError) as exc:
        msg = str(exc)
        LOG.error("ST rule validation failed: %s", msg)
        _write_gate_artifacts(
            html_path,
            xml_path,
            title="ST Rules Validation Error",
            case_name="st_rules",
            errors=1,
            details=[msg],
            error_messages=[msg],
        )
        return RULE_FAILURE

    if not skip_cassettes:
        cassette_ok, cassette_lines = _run_cassette_check(root)
        if not cassette_ok:
            for line in cassette_lines:
                OUT_LOG.info("%s", line)
            _write_gate_artifacts(
                html_path,
                xml_path,
                title="Replay Cassette Check Failed",
                case_name="verify_cassettes",
                failed=max(1, len(cassette_lines)),
                details=cassette_lines or ["verify_cassettes.py --check failed"],
                failure_messages=cassette_lines or ["verify_cassettes.py --check failed"],
            )
            return 1

    should_run_smoke = True
    if not skip_pr_check:
        if not pr_number:
            msg = "--ci-run requires --pr unless --skip-pr-check is specified"
            LOG.error("PR ST audit failed: %s", msg)
            _write_gate_artifacts(
                html_path,
                xml_path,
                title="PR ST Audit Execution Error",
                case_name="pr_st_audit",
                errors=1,
                details=[msg],
                error_messages=[msg],
            )
            return 1
        try:
            resolved_repo = _resolve_repo_arg(repo, owner)
            resolved_token = resolve_gitcode_token(root, explicit=token)
            report = check_pr_remote(
                root,
                rules,
                repo=resolved_repo,
                pr_number=pr_number,
                token=resolved_token,
                api_base=api_base,
                base=base,
                head=head,
                strict_live=strict_live,
            )
        except (HTTPError, URLError, ValueError, OSError, subprocess.CalledProcessError) as exc:
            msg = str(exc)
            LOG.error("PR ST audit failed: %s", msg)
            _write_gate_artifacts(
                html_path,
                xml_path,
                title="PR ST Audit Execution Error",
                case_name="pr_st_audit",
                errors=1,
                details=[msg],
                error_messages=[msg],
            )
            return 1
        _print_report(report, as_json=False)
        if not report.ok:
            remediation = (
                "Fix: run `uv run python scripts/select_st.py --run-local --base upstream/develop --head HEAD` "
                "locally and paste the generated report into the PR body's 'Associated ST Report' section."
            )
            details = [*report.errors, remediation]
            _write_gate_artifacts(
                html_path,
                xml_path,
                title="PR Associated ST Report Verification Failed",
                case_name="pr_st_audit",
                failed=max(1, len(report.errors)),
                details=details,
                failure_messages=report.errors,
            )
            return 1
        should_run_smoke = bool(report.plan.relevant_paths)

    smoke_targets = _deduplicate_st_targets(rules.get("ci_smoke", []))
    if not should_run_smoke or not smoke_targets:
        note = (
            "Exempt PR change: ST report check passed and ci_smoke execution skipped."
            if not should_run_smoke
            else "No ci_smoke targets configured; ST gate passed."
        )
        OUT_LOG.info("%s", note)
        _write_gate_artifacts(
            html_path,
            xml_path,
            title="ST CI Gate Skipped",
            case_name="ci_smoke",
            details=[note],
            skipped_reason=note,
        )
        return 0

    cmd = [sys.executable, "-m", "pytest", "-v", "-n", "2", "--dist=worksteal", "-o", "addopts=-ra"]
    if html_path is not None:
        html_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend([f"--html={html_path}", "--self-contained-html"])
    if xml_path is not None:
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.append(f"--junitxml={xml_path}")
    cmd.extend([*pytest_options, "--", *smoke_targets])

    env = {**os.environ, "CI": "true", "CORSI_REPLAY_MODE": "replay"}
    proc = subprocess.run(cmd, cwd=root, env=env, check=False)
    if proc.returncode != 0:
        fallback_msg = f"ci_smoke pytest exited with {proc.returncode}"
        missing_html = html_path is not None and not html_path.is_file()
        missing_xml = xml_path is not None and not xml_path.is_file()
        _write_gate_artifacts(
            html_path if missing_html else None,
            xml_path if missing_xml else None,
            title="ST CI Smoke Execution Error",
            case_name="ci_smoke",
            errors=1,
            details=[fallback_msg],
            error_messages=[fallback_msg],
        )
    return proc.returncode


def _resolve_repo_arg(repo: str | None, owner: str | None) -> str:
    if repo and "/" in repo:
        return repo
    if repo and owner:
        return f"{owner}/{repo}"
    raise ValueError("Specify --repo owner/repo (or --owner owner --repo repo)")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--plan", action="store_true", help="Compute scoped ST targets")
    modes.add_argument("--run-local", action="store_true", help="Execute local STs and emit Markdown table report")
    modes.add_argument("--verify-body", type=Path, help="Verify ST report inside a local PR body file (- for stdin)")
    modes.add_argument("--check-pr", action="store_true", help="Fetch a GitCode PR and audit its ST report")
    modes.add_argument("--check-rules", action="store_true", help="Validate scripts/st_selection.json")
    modes.add_argument("--ci-run", action="store_true", help="Audit PR ST report and run ci_smoke STs for CI")
    parser.add_argument("--light", action="store_true", help="Skip pytest collection in --check-rules")
    parser.add_argument("--base", help="Base commit/branch for local git diff")
    parser.add_argument("--head", help="Head commit/branch for local git diff")
    parser.add_argument("--include-live", action="store_true", help="Run matched live_env STs in --run-local")
    parser.add_argument(
        "--skip-live-reason",
        default=_DEFAULT_SKIP_LIVE_REASON,
        help="Skip reason when --include-live is off",
    )
    parser.add_argument("--strict-live", action="store_true", help="Reject skipped live_env entries during audit")
    parser.add_argument("--output", type=Path, help="Optional output file for --run-local Markdown report")
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="pytest-xdist worker count for --run-local replay_e2e (default: min(8, cpu_count); 1 for serial)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass .cache/validation/st_cache.json and force re-running all local ST targets (--run-local)",
    )
    parser.add_argument("--html", type=Path, default=Path("outputs/st_report.html"), help="HTML report for --ci-run")
    parser.add_argument("--junitxml", type=Path, help="Optional JUnit XML report path for --ci-run")
    parser.add_argument("--skip-cassettes", action="store_true", help="Skip cassette check during --ci-run")
    parser.add_argument("--skip-pr-check", action="store_true", help="Skip PR ST report check during --ci-run")
    parser.add_argument("--repo", help="GitCode repository (owner/repo, or repo when --owner is set)")
    parser.add_argument("--owner", help="GitCode repository owner when --repo omits owner")
    parser.add_argument("--pr", type=int, help="GitCode PR number for --check-pr or --ci-run")
    parser.add_argument("--token", help="GitCode API token override")
    parser.add_argument("--api-base", default="https://api.gitcode.com/api/v5", help="GitCode API v5 base URL")
    parser.add_argument("--json", action="store_true", help="Emit JSON output for --plan/--verify-body/--check-pr")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    _configure_cli_logging()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    pytest_options: list[str] = []
    if "--" in raw_argv:
        split = raw_argv.index("--")
        after = split + 1
        pytest_options, raw_argv = raw_argv[after:], raw_argv[:split]
    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    if pytest_options and not args.ci_run:
        parser.error("pytest options after '--' require --ci-run")
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be >= 1")
    if args.no_cache and not args.run_local:
        parser.error("--no-cache requires --run-local")
    try:
        if args.ci_run:
            return run_ci_st(
                ROOT,
                repo=args.repo,
                owner=args.owner,
                pr_number=args.pr,
                token=args.token,
                api_base=args.api_base,
                base=args.base,
                head=args.head,
                strict_live=args.strict_live,
                skip_cassettes=args.skip_cassettes,
                skip_pr_check=args.skip_pr_check,
                html_path=args.html,
                xml_path=args.junitxml,
                pytest_options=pytest_options,
            )

        if args.check_rules:
            paths = repo_inventory(ROOT)
            rules = load_st_rules(ROOT, repo_paths=paths)
            if not args.light:
                check_st_collection(ROOT, rules)
            OUT_LOG.info("ST selection rules valid")
            return 0

        rules = load_st_rules(ROOT)
        if args.check_pr:
            if not args.pr:
                parser.error("--check-pr requires --pr")
            repo = _resolve_repo_arg(args.repo, args.owner)
            token = resolve_gitcode_token(ROOT, explicit=args.token)
            report = check_pr_remote(
                ROOT,
                rules,
                repo=repo,
                pr_number=args.pr,
                token=token,
                api_base=args.api_base,
                base=args.base,
                head=args.head,
                strict_live=args.strict_live,
            )
            _print_report(report, args.json)
            return 0 if report.ok else 1

        changes, head_sha = collect_local_changes(ROOT, base=args.base, head=args.head)
        plan = build_st_plan(ROOT, changes, rules)
        if args.plan:
            _print_plan(plan, args.json)
            return 0

        if args.run_local:
            report_data, passed = execute_local_st(
                ROOT,
                plan,
                head_sha=head_sha,
                rules=rules,
                include_live=args.include_live,
                skip_live_reason=args.skip_live_reason,
                jobs=args.jobs,
                use_cache=not args.no_cache,
            )
            markdown = render_report_markdown(report_data)
            if args.output is not None:
                selection_common.atomic_write_text(args.output, markdown + "\n")
            OUT_LOG.info("%s", markdown)
            return 0 if passed else 1

        body = sys.stdin.read() if str(args.verify_body) == "-" else args.verify_body.read_text(encoding="utf-8")
        report = verify_report(plan, body, expected_head_sha=head_sha, strict_live=args.strict_live)
        _print_report(report, args.json)
        return 0 if report.ok else 1
    except RuleError as exc:
        LOG.error("Rule validation failed: %s", exc)
        return RULE_FAILURE
    except (HTTPError, URLError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        LOG.error("select_st failed: %s", exc)
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
