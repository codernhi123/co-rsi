#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Preview or execute the repository's Python test plan."""

import argparse
import ast
import json
import logging
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from time import perf_counter

try:
    import _selection_common as selection_common
except ModuleNotFoundError:
    from scripts import _selection_common as selection_common

PLAN_LOG = logging.getLogger(__name__ + ".plan")
ROOT = Path(__file__).resolve().parent.parent
UT = "tests/unit_tests/"
ST = "tests/system_tests/"
DOCUMENT_UT = UT + "test_managed_documents.py"
RULES = "scripts/ut_selection.json"
SELECTOR = "scripts/select_ut.py"
COMMON_SELECTOR = "scripts/_selection_common.py"
DOC_FILES = {
    "CONTRIBUTING.md",
    "CLAUDE.md",
    "AGENTS.md",
    "corsi/harness/AGENTS.md",
    "corsi/harness/CLAUDE.md",
}
CODE_ROOTS = ("corsi/", "examples/", "plugins/", "scripts/")
PYTEST_CI = ("-m", "pytest", "-v", "-n", "2", "--dist=worksteal")
RULE_FAILURE = 7
HUB_FANOUT_LIMIT = 15


class RuleError(ValueError):
    pass


git_executable = selection_common.git_executable
git = selection_common.run_git
names = selection_common.split_nul
resolve = selection_common.git_resolve
test_file = selection_common.is_test_file
_is_readme_file = selection_common.is_readme_file


def inventory(root, *, st_head=None):
    paths = names(git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    if st_head is None:
        return {path for path in paths if checkout_file(root, path)}
    # CI reports changed ST from the tested commit even if the checkout has been edited.
    files = {path for path in paths if not path.startswith(ST) and checkout_file(root, path)}
    for entry in names(git(root, "ls-tree", "-rz", st_head, "--", ST)):
        metadata, path = entry.split("\t", 1)
        if metadata.startswith(("100644 ", "100755 ")):
            files.add(path)
    return files


def checkout_file(root, path):
    file = root / path
    return file.is_file() and file.resolve() == file


def diff(root, *revisions):
    raw = git(root, "diff", "--name-status", "-z", "-M", "--no-ext-diff", *revisions, "--")
    yield from selection_common.parse_name_status_records(raw, keep_copy_source=True)


def merge_base(root, base, head):
    resolved = resolve(root, base)
    try:
        return git(root, "merge-base", resolved, head).decode().strip()
    except subprocess.CalledProcessError:
        return resolved


def changes_for(root, base, head):
    if head is None:
        changes = list(diff(root, "HEAD"))
        changes.extend(("A", path) for path in names(git(root, "ls-files", "-z", "--others", "--exclude-standard")))
        return changes
    try:
        return list(diff(root, merge_base(root, base, head), head))
    except subprocess.CalledProcessError:
        return None


def matches(path, pattern):
    return path.startswith(pattern) if pattern.endswith("/") else path == pattern.partition("::")[0]


def target_covers(parent, child):
    if parent == child:
        return True
    if "::" in parent:
        return "::" in child and child.startswith((parent + "[", parent + "::"))
    return matches(child.partition("::")[0], parent)


def targets_overlap(first, second):
    return target_covers(first, second) or target_covers(second, first)


def deduplicate(targets):
    targets = set(targets)
    return sorted(
        target
        for target in targets
        if not any(target_covers(other, target) for other in targets if other != target)
    )


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RuleError(f"duplicate field or group name {key!r}")
        result[key] = value
    return result


def fields(value, expected, label):
    if not isinstance(value, dict) or value.keys() != expected:
        raise RuleError(f"{label}: expected fields {sorted(expected)}")


def entries(value, label, paths, *, tests=False, empty=False, test_prefix=UT):
    if not isinstance(value, list) or (not value and not empty):
        raise RuleError(f"{label}: expected {'a list' if empty else 'a nonempty list'}")
    seen = set()
    for item in value:
        if not isinstance(item, str) or item in seen:
            raise RuleError(f"{label}: invalid or duplicate entry {item!r}")
        seen.add(item)
        path = item.partition("::")[0] if tests else item
        normalized = PurePosixPath(path)
        canonical = normalized.as_posix() == path.removesuffix("/") and path not in {".", "./", ""}
        relative = not normalized.is_absolute() and ".." not in normalized.parts
        forbidden = any(marker in path for marker in ("\\", "\0", "::")) or "\0" in item or "" in item.split("::")
        if forbidden or not relative or not canonical:
            raise RuleError(f"{label}: invalid repository path or node {item!r}")
        valid_target = test_file(path, test_prefix) or (
            "::" not in item and path.startswith(test_prefix) and path.endswith("/")
        )
        if tests and not valid_target:
            tier = "UT" if test_prefix == UT else "ST"
            raise RuleError(f"{label}: expected a {tier} target, got {item!r}")
        if paths is None:
            continue
        available = paths if not tests else {candidate for candidate in paths if test_file(candidate, test_prefix)}
        if not any(matches(candidate, path) for candidate in available):
            raise RuleError(f"{label}: no matching file for {item!r}")


def load_rules(root, paths, *, rules_root=None):
    rules_root = rules_root or root
    if not checkout_file(rules_root, RULES):
        raise RuleError(f"{RULES}: expected a regular repository file")
    try:
        return parse_rules((rules_root / RULES).read_text(encoding="utf-8"), paths)
    except (OSError, ValueError) as exc:
        raise RuleError(f"{RULES}: {exc}") from exc


def _validate_base_group_disjoint(base_targets, groups):
    for name, group in groups.items():
        for target in group["tests"]:
            overlap = next(
                (base_target for base_target in base_targets if targets_overlap(base_target, target)),
                None,
            )
            if overlap is not None:
                raise RuleError(f"groups.{name}.tests: {target!r} overlaps with base target {overlap!r}")


def parse_rules(content, paths=None):
    rules = json.loads(content, object_pairs_hook=unique_fields)
    if isinstance(rules, dict):
        rules.pop("enabled_scopes", None)  # Historical PR snapshots carried this rollout setting.
        rules.pop("replay_e2e", None)  # Moved to scripts/st_selection.json ci_smoke.
    fields(rules, {"base", "groups"}, RULES)
    entries(rules["base"], "base", paths, tests=True, empty=True)
    if any("::" not in target or not test_file(target.partition("::")[0], UT) for target in rules["base"]):
        raise RuleError("base: register individual test nodes (file.py::test_name), not whole files or directories")
    groups = rules["groups"]
    if not isinstance(groups, dict):
        raise RuleError("groups: expected named groups")
    for name, group in groups.items():
        if not name.strip():
            raise RuleError("groups: empty group name")
        label = f"groups.{name}"
        fields(group, {"sources", "tests"}, label)
        entries(group["sources"], f"{label}.sources", paths)
        entries(group["tests"], f"{label}.tests", paths, tests=True)
    _validate_base_group_disjoint(rules["base"], groups)
    return rules


def rule_targets(rules):
    return set(rules["base"]).union(*(g["tests"] for g in rules["groups"].values()))


# Collect each declared target independently within one pytest process. A directory
# with zero items must fail even if another target collected successfully.
COLLECT = """
import json
import pytest
import sys

class Collector:
    def pytest_collection_finish(self, session):
        with open(sys.argv[1], "w", encoding="utf-8") as output:
            json.dump([item.nodeid for item in session.items], output)

sys.exit(pytest.main(["-o", "addopts=", "--collect-only", "-q", *sys.argv[2:]], plugins=[Collector()]))
"""


def check_collection(root, targets):
    if not targets:
        return
    with tempfile.TemporaryDirectory(prefix="corsi-ut-collect-") as tmp:
        report = Path(tmp) / "nodes.json"
        result = subprocess.run(
            [sys.executable, "-c", COLLECT, str(report), *deduplicate(targets)],
            capture_output=True,
            text=True,
            cwd=root,
            check=False,
        )
        nodes = json.loads(report.read_text(encoding="utf-8")) if report.exists() else []

    def collected(target):
        return any(target_covers(target, node) for node in nodes)

    missing = [target for target in sorted(targets) if not collected(target)]
    if result.returncode or missing:
        raise RuleError(
            f"pytest collection exit={result.returncode}; missing targets={missing!r}\n"
            + (result.stdout + result.stderr if result.returncode else "")
        )


def module(path):
    parts = PurePosixPath(path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imports(tree, path, modules, packages):
    package = module(path).split(".")
    if not path.endswith("/__init__.py"):
        package.pop()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            prefix = package[: len(package) - node.level + 1] if node.level else []
            parent = ".".join([*prefix, *([node.module] if node.module else [])])
            targets = [parent, *(f"{parent}.{item.name}" for item in node.names)]
        else:
            continue
        for target in targets:
            if target in modules:
                yield target
            parts = target.split(".")
            for depth in range(1, len(parts)):
                ancestor = ".".join(parts[:depth])
                if ancestor in packages:
                    yield ancestor


def reverse_imports(root, paths, changed):
    python_files = {
        path for path in paths if path.endswith(".py") and path.startswith((*CODE_ROOTS, UT, "tests/support/"))
    }
    modules = {module(path) for path in python_files | changed}
    packages = {module(path) for path in python_files | changed if path.endswith("/__init__.py")}
    reverse = defaultdict(set)
    for path in sorted(python_files):
        try:
            tree = ast.parse((root / path).read_bytes(), filename=path)
        except (SyntaxError, OSError, ValueError) as exc:
            raise ValueError(f"{path}: import analysis failed: {exc}") from exc
        for imported in imports(tree, path, modules, packages):
            if imported != module(path):
                reverse[imported].add(path)
    return reverse


def mirror(path):
    for root in CODE_ROOTS:
        if path.startswith(root):
            relative = PurePosixPath(path.removeprefix(root) if root == "corsi/" else path)
            if root == "plugins/":
                relative = PurePosixPath(*(part.replace("-", "_") for part in relative.parts))
            return UT + str(relative.with_name("test_" + relative.name))
    return None


@dataclass
class Plan:
    reasons: dict = field(default_factory=lambda: defaultdict(set))
    unmatched: list = field(default_factory=list)
    fallback: list = field(default_factory=list)
    system: set = field(default_factory=set)
    collection_targets: list = field(default_factory=list)
    rule_error: str | None = None
    product: bool = False

    @property
    def candidate(self):
        return deduplicate(self.reasons)

    @property
    def targets(self):
        unit = self.candidate
        if self.rule_error:
            return []
        if self.product and self.fallback:
            return [UT]
        return unit


def documentation(path):
    return (
        path in DOC_FILES
        or _is_readme_file(path)
        or (
            path.startswith(("docs/", ".agents/agent-docs/", ".agents/skills/", "plugins/rsi-lab/skills/"))
            and path.endswith(".md")
        )
    )


def shared(path):
    return path in {
        SELECTOR,
        COMMON_SELECTOR,
        "pyproject.toml",
        "pytest.ini",
        ".pytest.ini",
        "setup.cfg",
        "tox.ini",
    } or path in {"conftest.py", "tests/conftest.py"} or PurePosixPath(path).name == "pytest_plugins.py"


def _subsystem(path):
    stripped = path.removeprefix("corsi/")
    parts = PurePosixPath(stripped).parts
    if not parts:
        return ""
    if path.startswith("corsi/"):
        return f"corsi/{parts[0]}"
    if parts[0] in {"examples", "plugins"} and len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _allows_two_hop(source, importer, reverse):
    if not (importer.startswith("tests/support/") or _subsystem(importer) == _subsystem(source)):
        return False
    ut_importers = sum(1 for candidate in reverse.get(module(importer), ()) if test_file(candidate, UT))
    return ut_importers <= HUB_FANOUT_LIMIT


def automatic_matches(path, paths, python_changes, reverse):
    found = defaultdict(set)
    if path in paths and test_file(path, UT):
        found[path].add("changed UT")
    if path in python_changes:
        mirrored = mirror(path)
        if mirrored in paths:
            found[mirrored].add("mirror")
        for importer in reverse.get(module(path), ()):
            if test_file(importer, UT):
                found[importer].add("direct import")
            if not _allows_two_hop(path, importer, reverse):
                continue
            for test in reverse.get(module(importer), ()):
                if test_file(test, UT):
                    found[test].add(f"two-hop import via {importer}")
    return found


def unmatched_code_files(root, paths, rules, *, roots=("corsi/", "plugins/", "scripts/")):
    """Return non-__init__ Python files under roots with no automatic or group UT association."""
    prod_py = set()
    for path in paths:
        if not path.endswith(".py") or not path.startswith(roots):
            continue
        if not shared(path) and PurePosixPath(path).name != "__init__.py":
            prod_py.add(path)
    reverse = reverse_imports(root, paths, prod_py)
    unmatched = []
    for path in sorted(prod_py):
        if automatic_matches(path, paths, prod_py, reverse):
            continue
        if any(
            matches(path, item)
            for group in rules["groups"].values()
            for item in (*group["sources"], *group["tests"])
        ):
            continue
        unmatched.append(path)
    return unmatched


def orphan_ut_files(root, paths, rules):
    """Return UT files that cannot be selected by changing any production source file."""
    prod_py = set()
    for path in paths:
        if path.endswith(".py") and path.startswith(CODE_ROOTS) and not shared(path):
            prod_py.add(path)
    reverse = reverse_imports(root, paths, prod_py)
    reachable = {UT + "scripts/test_select_ut.py"}
    for path in sorted(prod_py):
        reachable.update(automatic_matches(path, paths, prod_py, reverse))
    for group in rules["groups"].values():
        reachable.update(group["tests"])
    ut_files = sorted(path for path in paths if test_file(path, UT))
    return [
        path
        for path in ut_files
        if not any(targets_overlap(target, path) for target in reachable)
    ]


def check_group_overlap(root, paths, groups):
    python_paths = {path for path in paths if path.endswith(".py") and not shared(path)}
    reverse = reverse_imports(root, paths, python_paths)
    all_pairs = set()
    all_hits = set()
    redundant = []
    for name, group in groups.items():
        targets = {path for path in paths if test_file(path, UT) and any(matches(path, t) for t in group["tests"])}
        sources = {path for path in paths if any(matches(path, source) for source in group["sources"])}
        pairs = {(source, target) for source in sources for target in targets}
        hits = set()
        complete = True
        for path in sources | targets:
            found = targets.intersection(automatic_matches(path, paths, python_paths, reverse))
            if found != targets:
                complete = False
            if path in sources:
                hits.update((path, target) for target in found)
        all_pairs.update(pairs)
        all_hits.update(hits)
        if complete:
            redundant.append(f"groups.{name}: all targets already selected automatically for every trigger")
        elif len(hits) * 100 >= len(pairs) * 60:
            logging.getLogger(__name__).warning(
                f"Review groups.{name}: overlap {len(hits)}/{len(pairs)} (threshold 60%). "
                "Verify the remaining dynamic bindings and narrow the group if unnecessary.",
            )
    if all_pairs and len(all_hits) * 100 >= len(all_pairs) * 20:
        logging.getLogger(__name__).warning(
            f"Review all groups: overlap {len(all_hits)}/{len(all_pairs)} (threshold 20%). "
            "Audit dynamic bindings across the table.",
        )
    if redundant:
        raise RuleError("\n".join(redundant))


def select(root, paths, changes, rules, rule_error=None):
    plan = Plan(rule_error=rule_error)
    if changes is None:
        plan.product = True
        plan.fallback.append("incremental Git diff unavailable")
        return plan
    product = set()
    for status, path in changes:
        if test_file(path, ST):
            if status == "D":
                PLAN_LOG.info("Deleted ST: %s", path)
            elif path in paths:
                plan.system.add(path)
            continue
        if status == "T" and not path.startswith(".agents/skills/"):
            plan.fallback.append(f"{path}: Git file type changed")
            product.add(path)
        if documentation(path):
            plan.reasons[DOCUMENT_UT].add(f"{path}: documentation")
            continue
        if path.startswith(".agents/skills/"):
            continue
        elif status != "T":
            product.add(path)
            if shared(path):
                plan.fallback.append(f"{path}: shared test input")
            elif status != "D" and (status not in {"A", "M"} or path not in paths):
                plan.fallback.append(f"{path}: unsupported or missing checkout file ({status})")
    plan.product = bool(product or rule_error)
    if rules is None:
        return plan

    for target in rules["base"]:
        plan.reasons[target].add("base")
    python_changes = {path for path in product if path.endswith(".py") and not shared(path)}
    reverse = {}
    if python_changes:
        try:
            reverse = reverse_imports(root, paths, python_changes)
        except ValueError as exc:
            plan.fallback.append(str(exc))
            reverse = {}
    for path in sorted(product):
        found = automatic_matches(path, paths, python_changes, reverse)
        if path.startswith(UT) and PurePosixPath(path).name == "conftest.py":
            directory = path.rsplit("/", 1)[0] + "/"
            if any(candidate.startswith(directory) and test_file(candidate, UT) for candidate in paths):
                found[directory].add("local conftest")
        for name, group in rules["groups"].items():
            if any(matches(path, item) for item in (*group["sources"], *group["tests"])):
                for target in group["tests"]:
                    found[target].add(f"group {name}")
        for target, reasons in found.items():
            plan.reasons[target].update(f"{path}: {reason}" for reason in reasons)
        if not found and not shared(path):
            plan.unmatched.append(path)
    return plan


def add_changed_rule_targets(plan, previous, current, paths):
    targets = set()
    targets.update(current.get("base", []))
    for old in previous.get("base", []):
        # A removed node may no longer collect. Exercise its surviving file.
        targets.add(old if old in targets else old.partition("::")[0])
    old_groups = previous.get("groups", {})
    for name in old_groups.keys() | current["groups"].keys():
        old = old_groups.get(name, {})
        new = current["groups"].get(name, {})
        if old != new:
            new_tests = new.get("tests", [])
            targets.update(new_tests)
            for old_target in old.get("tests", []):
                targets.add(old_target if old_target in new_tests else old_target.partition("::")[0])
    targets.add(UT + "scripts/test_select_ut.py")
    for target in targets:
        if any(matches(path, target) for path in paths):
            plan.reasons[target].add("selection rules changed")
    if RULES in plan.unmatched:
        plan.unmatched.remove(RULES)


def _is_verbosity_flag(opt):
    if opt in {"--verbose", "--quiet"} or opt.startswith("--verbosity"):
        return True
    if opt.startswith("-") and not opt.startswith("--"):
        return set(opt[1:]) in ({"v"}, {"q"})
    return False


def _has_verbosity_option(pytest_options):
    return any(_is_verbosity_flag(opt) for opt in pytest_options)


def _is_xdist_flag(opt):
    if opt in {"-n", "--numprocesses"} or opt.startswith("--numprocesses="):
        return True
    if opt.startswith("-n") and len(opt) > 2:
        suffix = opt[2:]
        return suffix.isdigit() or suffix in {"auto", "logical"}
    return False


def _has_xdist_option(pytest_options):
    return any(_is_xdist_flag(opt) for opt in pytest_options)


def _resolve_local_jobs(targets, jobs):
    if jobs is not None:
        return jobs
    default_jobs = selection_common.default_local_jobs()
    if targets and all("::" in target for target in targets):
        return min(default_jobs, len(targets))
    return default_jobs


def build_pytest_command(targets, *, ci_run, pytest_options=(), jobs=None, verbose=False):
    """Build the pytest argv for CI (--ci-run) or local (--run) execution."""
    if ci_run:
        return [sys.executable, *PYTEST_CI, *pytest_options, "--", *targets]
    cmd = [sys.executable, "-m", "pytest"]
    if not _has_verbosity_option(pytest_options):
        cmd.append("-v" if verbose else "-q")
    if not _has_xdist_option(pytest_options):
        worker_count = _resolve_local_jobs(targets, jobs)
        if worker_count > 1 and selection_common.has_xdist():
            cmd.extend(["-n", str(worker_count), "--dist=worksteal"])
    cmd.extend([*pytest_options, "--", *targets])
    return cmd


def print_plan(plan, targets, *, verbose=True):
    if verbose:
        for target, reasons in sorted(plan.reasons.items()):
            for reason in sorted(reasons):
                PLAN_LOG.info("  %r <- %s", target, reason)
    PLAN_LOG.info("Candidate UT: %r", plan.candidate)
    for path in plan.unmatched:
        if path.endswith(".py") and path.startswith(CODE_ROOTS):
            PLAN_LOG.warning("No UT association (unmatched code): %s", path)
        else:
            PLAN_LOG.info("No UT association: %s", path)
    for reason in plan.fallback:
        PLAN_LOG.info("Full UT: %s", reason)
    if plan.rule_error:
        PLAN_LOG.info("Rule validation failed: %s", plan.rule_error)
    if plan.system:
        PLAN_LOG.info("Local ST: %r", sorted(plan.system))
    PLAN_LOG.info("Execution targets: %r", targets)


def plan_for(root, paths, changes, *, collect, rules_root=None, full_check=False, previous=None):
    try:
        rules = load_rules(root, paths, rules_root=rules_root)
        if full_check:
            check_group_overlap(root, paths, rules["groups"])
        targets = rule_targets(rules)
        if changes is not None and not any(shared(path) or path == RULES for _, path in changes):
            targets = {target for target in targets if any(matches(path, target) for _, path in changes)}
        if collect:
            check_collection(root, targets)
    except RuleError as exc:
        return select(root, paths, changes, None, str(exc))
    plan = select(root, paths, changes, rules)
    if previous is not None:
        add_changed_rule_targets(plan, previous, rules, paths)
    plan.collection_targets = sorted(targets)
    return plan


def head_preview(root, head, changes, *, replay, previous=None):
    # Git's archive may honor export-ignore. Populate the exact Git tree instead.
    with tempfile.TemporaryDirectory(prefix="corsi-ut-head-") as tmp:
        temporary = Path(tmp).resolve()
        snapshot = temporary / "tree"
        snapshot.mkdir()
        env = {**os.environ, "GIT_INDEX_FILE": str(temporary / "index")}
        subprocess.run([git_executable(), "read-tree", head], cwd=root, env=env, check=True, capture_output=True)
        subprocess.run(
            [git_executable(), "checkout-index", "--all", f"--prefix={snapshot}/"],
            cwd=root,
            env=env,
            check=True,
            capture_output=True,
        )
        paths = {
            path
            for path in names(git(root, "ls-tree", "-r", "--name-only", "-z", head))
            if checkout_file(snapshot, path)
        }
        return plan_for(snapshot, paths, changes, collect=False, rules_root=root if replay else None, previous=previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preview", action="store_true")
    modes.add_argument("--ci-run", action="store_true", help="execute CI targets with pytest options after --")
    modes.add_argument("--run", action="store_true", help="execute local targets with pytest options after --")
    modes.add_argument("--ci-plan", type=Path, metavar="FILE", help="write a CI plan without collecting tests")
    modes.add_argument("--check-rules", action="store_true")
    parser.add_argument("--light", action="store_true", help="check rule schema and paths only")
    parser.add_argument("--base", help="comparison baseline commit")
    parser.add_argument("--head", help="commit under test")
    parser.add_argument("--replay", action="store_true", help="preview a historical head using the current rules")
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="pytest-xdist worker count for --run (default: min(8, cpu_count); 1 for serial)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show per-target selection reasons and run pytest with -v in --run mode",
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    pytest_options = []
    if "--" in argv:
        split = argv.index("--")
        pytest_options, argv = argv[split + 1:], argv[:split]
    args = parser.parse_args(argv)
    if pytest_options and not (args.ci_run or args.run):
        parser.error("pytest options require --run or --ci-run")
    if args.jobs is not None:
        if not args.run:
            parser.error("--jobs requires --run")
        if args.jobs < 1:
            parser.error("--jobs must be >= 1")
    if args.verbose and not args.run:
        parser.error("--verbose requires --run")
    if args.ci_plan or args.ci_run:
        if not args.head:
            parser.error("CI modes require --head")
    elif (args.base is None) != (args.head is None) or (args.check_rules and args.head is not None):
        parser.error("--base and --head must be paired and are for preview or run")
    if args.light and not args.check_rules:
        parser.error("--light requires --check-rules")
    if args.replay and (not args.preview or args.head is None):
        parser.error("--replay requires --preview with --base and --head")
    started = perf_counter()
    try:
        if args.check_rules:
            paths = inventory(ROOT)
            rules = load_rules(ROOT, paths)
            if not args.light:
                check_group_overlap(ROOT, paths, rules["groups"])
                check_collection(ROOT, rule_targets(rules))
            PLAN_LOG.info("UT selection rules valid")
            return 0
        head = resolve(ROOT, args.head) if args.head is not None else None
        requires_checkout = args.run or args.ci_plan or args.ci_run
        current = resolve(ROOT, "HEAD") if head is not None else None
        if requires_checkout and head != current:
            parser.error(f"expected --head {head}, checked out HEAD {current}")
        changes = None if (args.ci_plan or args.ci_run) and args.base is None else changes_for(ROOT, args.base, head)
        workspace = []
        if args.run and head is not None:
            workspace = changes_for(ROOT, None, None)
            for status, path in workspace:
                PLAN_LOG.info("Workspace change: %s %r", status, path)
            if changes is not None:
                by_path = {path: status for status, path in changes}
                by_path.update((path, status) for status, path in workspace)
                changes = [(status, path) for path, status in by_path.items()]
        if changes == []:
            if args.run:
                PLAN_LOG.info("No local changes detected; nothing to run")
                return 0
            parser.error("empty Git diff")
        check_rules = changes is None or any(path in {RULES, SELECTOR, COMMON_SELECTOR} for _, path in changes)
        use_workspace = head is None or requires_checkout
        if not use_workspace and head == current and not args.replay:
            use_workspace = not changes_for(ROOT, None, None)
        previous = None
        if changes and any(path == RULES for _, path in changes):
            previous = {}
            if ("A", RULES) not in changes:
                if head is not None:
                    try:
                        old_ref = merge_base(ROOT, args.base, head)
                    except subprocess.CalledProcessError:
                        old_ref = args.base
                else:
                    old_ref = "HEAD"
                try:
                    previous = parse_rules(git(ROOT, "show", f"{old_ref}:{RULES}"))
                except ValueError as exc:
                    PLAN_LOG.warning("Ignoring invalid baseline rules at %s: %s", old_ref, exc)
        if use_workspace and not args.replay:
            ci_st = (args.ci_plan or args.ci_run) and any(test_file(path, ST) for _, path in changes or ())
            paths = inventory(ROOT, st_head=head) if ci_st else inventory(ROOT)
            plan = plan_for(
                ROOT, paths, changes, collect=not args.ci_plan,
                full_check=args.ci_run and check_rules, previous=previous,
            )
            if changes is None:
                plan.system.update(path for _, path in workspace if path in paths and test_file(path, ST))
        else:
            plan = head_preview(ROOT, head, changes, replay=args.replay, previous=previous)
            if args.replay:
                PLAN_LOG.info("Replay uses the current rules against files from --head")
            PLAN_LOG.info("Historical preview: pytest collection was not run")
    except subprocess.CalledProcessError as exc:
        logging.getLogger(__name__).error("Git input error: %s", exc.stderr.decode(errors="replace").strip())
        return 2
    except RuleError as exc:
        logging.getLogger(__name__).error("Rule validation failed: %s", exc)
        return RULE_FAILURE
    targets = deduplicate([*plan.targets, *plan.system]) if args.run else plan.targets
    print_plan(plan, targets, verbose=not args.run or args.verbose)
    PLAN_LOG.info("Selection: %.3fs", perf_counter() - started)
    if plan.rule_error and not args.ci_plan:
        return RULE_FAILURE
    if args.ci_plan:
        payload = {
            "head": head,
            "base": args.base,
            "action": "run" if plan.targets else "skip",
            "targets": plan.targets,
            "candidate_ut": plan.candidate,
            "collection_targets": plan.collection_targets,
            "changed_st": sorted(plan.system),
            "reasons": {target: sorted(reasons) for target, reasons in plan.reasons.items()},
            "fallback": plan.fallback,
            "unmatched": plan.unmatched,
            "rule_error": plan.rule_error,
            "check_rules": check_rules,
        }
        selection_common.atomic_write_text(args.ci_plan, json.dumps(payload, ensure_ascii=True))
        return RULE_FAILURE if plan.rule_error else 0
    status = 0
    if args.ci_run and not plan.targets:
        return 77
    if (args.run or args.ci_run) and targets:
        pytest_started = perf_counter()
        pytest_cmd = build_pytest_command(
            targets,
            ci_run=args.ci_run,
            pytest_options=pytest_options,
            jobs=args.jobs,
            verbose=args.verbose,
        )
        status = subprocess.run(pytest_cmd, cwd=ROOT, check=False).returncode
        PLAN_LOG.info(
            "pytest exit=%s, pytest=%.3fs, total=%.3fs",
            status,
            perf_counter() - pytest_started,
            perf_counter() - started,
        )
    return RULE_FAILURE if plan.rule_error else status


if __name__ == "__main__":
    PLAN_LOG.setLevel(logging.INFO)
    PLAN_LOG.addHandler(logging.StreamHandler(sys.stdout))
    PLAN_LOG.propagate = False
    sys.exit(main())
