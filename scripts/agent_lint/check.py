"""Check local Markdown section references in developer instructions."""

import argparse
import ast
import hashlib
import json
import logging
import re
import runpy
import shutil
import subprocess
import sys
import unicodedata
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "docs/testing.md",
    "tests/README.md",
    "src/corsi/agents/AGENTS.md",
    "src/corsi/agents/CLAUDE.md",
    ".agents/skills",
    ".agents/agent-docs",
    "plugins/rsi-lab/skills",
)
SKILL_PREFIXES = (".agents/skills/", "plugins/rsi-lab/skills/")
REF_PREFIXES = (
    "src/corsi/",
    "adapters/",
    "library/",
    "config/",
    "examples/",
    "scripts/",
    "docs/",
    "tests/",
    ".agents/agent-docs/",
)
SPEC_FILE_RE = re.compile(r"^S[-_]\d+[-_][A-Za-z0-9_-]+\.md$")
MODULE_SYMBOL_RE = re.compile(r"^(corsi\.[a-zA-Z0-9_.]+):([A-Za-z_][A-Za-z0-9_]*)$")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
PLAIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./(\"-])((?:src/corsi|adapters|library|config|examples|scripts|docs|tests|\.agents/agent-docs)"
    r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|md|yaml|yml|json|sh))"
)


def source(root, path):
    name = path.relative_to(root).as_posix()
    return name in SOURCES or (name.startswith((*SKILL_PREFIXES, ".agents/agent-docs/")) and path.suffix == ".md")


@cache
def git_executable():
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git executable not found")
    return str(Path(executable).absolute())


def git_paths(root, *args):
    output = subprocess.check_output([git_executable(), "-C", root, args[0], "-z", *args[1:]])
    return {root / name.decode() for name in output.split(b"\0") if name}


def changed(root, *pathspecs):
    # One read includes staged, unstaged, and untracked paths. Treat renames as
    # deletion + addition so incoming references to the old name are checked.
    records = subprocess.check_output(
        [
            git_executable(),
            "-C",
            root,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--",
            *(pathspecs or ("*.md",)),
        ]
    )
    return {root / record[3:].decode() for record in records.split(b"\0") if record}


class AnchorIds(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name == "id" or (tag == "a" and name == "name"):
                self.ids.add(value)


def heading_ids(tokens):
    html = AnchorIds()
    ids = set()
    for i, token in enumerate(tokens):
        for item in token.children or [token]:
            if item.type in {"html_block", "html_inline"}:
                html.feed(item.content)
        if token.type != "heading_open":
            continue
        title = "".join(t.content for t in tokens[i + 1].children if t.type in {"text", "code_inline"})
        slug = "".join(c for c in title.lower() if c in "-_ " or unicodedata.category(c)[0] in "LMN").replace(" ", "-")
        anchor = slug
        n = 0
        while anchor in ids:
            n += 1
            anchor = f"{slug}-{n}"
        ids.add(anchor)
    return sorted(ids | html.ids)


def document_links(tokens):
    links = []
    for token in tokens:
        for child in token.children or ():
            if child.type == "link_open":
                links.append((token.map[0] + 1 if token.map else 1, child.attrGet("href")))
    return links


def diagnostics(root, paths=None, parsed=None):
    # Cache only pure parsing results. Always resolve links against the live tree.
    if parsed is None:
        parsed = {}

    @cache
    def parser():
        from markdown_it import MarkdownIt

        return MarkdownIt("commonmark").enable("table")

    def extract(path, body, field, build):
        key = str(path.relative_to(root))
        digest = hashlib.sha256(body.encode()).hexdigest()
        entry = parsed.get(key)
        if entry is None or entry["digest"] != digest:
            entry = parsed[key] = {"digest": digest}
        if field not in entry:
            entry[field] = build(parser().parse(body))
        return entry[field]

    @cache
    def headings(path):
        return extract(path, path.read_text(), "headings", heading_ids)

    names = {p.name for p in paths} if paths is not None else set()
    issues = []
    files = git_paths(root, "ls-files", "--cached", "--others", "--exclude-standard", "--", *SOURCES)
    for path in sorted(files):
        if not source(root, path) or not path.is_file() or path.is_symlink():
            continue
        body = path.read_text()
        if paths is not None and path not in paths:
            if "%" not in body and not any(name in body for name in names):
                continue
        if "#" not in body and "]" not in body:
            continue
        for line, href in extract(path, body, "links", document_links):
            url = urlsplit(href)
            if url.scheme or url.netloc:
                continue
            if not url.path and not url.fragment:
                continue
            dest = (path.parent / unquote(url.path)).resolve() if url.path else path
            if not dest.is_relative_to(root):
                continue
            if paths is not None and dest not in paths and path not in paths:
                continue
            if not dest.exists():
                issues.append(f"{path.relative_to(root)}:{line} DOC_LINK 本地引用不存在：{unquote(href)}")
            elif url.fragment and dest.suffix.lower() == ".md":
                if unquote(url.fragment) not in headings(dest):
                    issues.append(f"{path.relative_to(root)}:{line} DOC_LINK 章节引用失效：{unquote(href)}")
    return issues


def _instruction_files(root, paths=None):
    files = git_paths(
        root,
        "ls-files",
        "--cached",
        "--",
        "AGENTS.md",
        "CONTRIBUTING.md",
        "docs/testing.md",
        "tests/README.md",
        "src/corsi/agents/AGENTS.md",
        ".agents/skills",
        "plugins/rsi-lab/skills",
    )
    if paths is not None:
        for path in paths:
            if source(root, path) and not path.relative_to(root).as_posix().startswith(".agents/agent-docs/"):
                files.add(path)
    return sorted(p for p in files if p.suffix == ".md" and p.is_file() and not p.is_symlink())


def _resolve_module_file(root, module_name):
    parts = module_name.split(".")
    py_file = root / "src" / Path(*parts[:-1], parts[-1] + ".py")
    if py_file.is_file():
        return py_file
    pkg_init = root / "src" / Path(*parts, "__init__.py")
    return pkg_init if pkg_init.is_file() else None


def _check_inline_ref(root, rel, line_no, token):
    if any(ch in token for ch in "<>*?{} \t") or token.endswith("/"):
        return None
    if token.startswith(REF_PREFIXES) or SPEC_FILE_RE.match(token):
        candidates = [root / token]
        if SPEC_FILE_RE.match(token):
            candidates.append(root / ".agents/agent-docs/specs" / token)
        if not any(cand.exists() for cand in candidates):
            return f"{rel}:{line_no} DOC_REF 引用路径不存在：{token}"
        return None
    matched = MODULE_SYMBOL_RE.match(token)
    if matched:
        mod, sym = matched.groups()
        module_file = _resolve_module_file(root, mod)
        if module_file is None:
            return f"{rel}:{line_no} DOC_REF 模块引用不存在：{token}"
        if sym not in module_file.read_text(encoding="utf-8"):
            if root != ROOT:
                return f"{rel}:{line_no} DOC_REF 模块引用不存在：{token}"
            import importlib

            if not hasattr(importlib.import_module(mod), sym):
                return f"{rel}:{line_no} DOC_REF 模块引用不存在：{token}"
    return None


def reference_diagnostics(root, paths=None):
    issues = []
    for path in _instruction_files(root, paths):
        rel = path.relative_to(root)
        in_fence = False
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for match in INLINE_CODE_RE.finditer(line):
                issue = _check_inline_ref(root, rel, line_no, match.group(1).strip())
                if issue:
                    issues.append(issue)
            for match in PLAIN_PATH_RE.finditer(line):
                tok = match.group(1)
                if not (root / tok).exists() and not (path.parent / tok).exists():
                    issues.append(f"{rel}:{line_no} DOC_REF 引用路径不存在：{tok}")
    return issues


def instruction_diagnostics(root):
    import yaml

    issues = []
    for rel in ("CLAUDE.md", "src/corsi/agents/CLAUDE.md"):
        importer = root / rel
        if importer.is_file() and importer.read_text(encoding="utf-8").strip() != "@AGENTS.md":
            issues.append(f"{rel} CLAUDE_IMPORT 入口文件须仅包含 @AGENTS.md")
    skills = git_paths(
        root,
        "ls-files",
        "--cached",
        "--",
        ".agents/skills/*/SKILL.md",
        "plugins/rsi-lab/skills/*/SKILL.md",
    )
    for path in sorted(skills):
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_text(encoding="utf-8")
        parts = text.split("---", 2)
        meta = yaml.safe_load(parts[1]) if text.startswith("---") and len(parts) >= 3 else None
        rel = path.relative_to(root)
        if not isinstance(meta, dict) or meta.get("name") != path.parent.name:
            issues.append(f"{rel} SKILL_META name 须与目录名 {path.parent.name} 一致")
        elif not str(meta.get("description") or "").strip():
            issues.append(f"{rel} SKILL_META 缺少 description")
    return issues


LAYER_FORBIDDEN = {
    "contracts": ("corsi.substrate", "corsi.kernel", "corsi.orchestration", "corsi.run", "corsi.views"),
    "substrate": ("corsi.kernel", "corsi.orchestration", "corsi.run", "corsi.views"),
    "kernel": ("corsi.run", "corsi.views"),
    "views": ("corsi.reports",),
}
LAYER_ALLOWLIST = frozenset(
    {
        ("src/corsi/substrate/sandbox/process.py", "corsi.kernel.execution.supervisor"),
        ("src/corsi/substrate/reporting.py", "corsi.views"),
        ("src/corsi/kernel/assembly.py", "corsi.run.run_format"),
        ("src/corsi/kernel/assembly.py", "corsi.run.broker_environment"),
    }
)
ADAPTER_REVERSE_ALLOWLIST = frozenset(
    {
        ("src/corsi/substrate/sandbox/experiment_broker.py", "adapters.targets.harness.liteagent"),
        ("src/corsi/adapters/targets/local.py", "adapters.targets.harness.liteagent"),
        ("src/corsi/adapters/targets/games/__init__.py", "adapters.targets.games"),
        ("src/corsi/adapters/shared/backends.py", "adapters.workers.jiuwenswarm.worker"),
        ("src/corsi/adapters/benchmarks/registration.py", "adapters.benchmarks.registry"),
        ("src/corsi/adapters/benchmarks/jevbench/harness_jev.py", "adapters.benchmarks.jevbench.benchmark"),
        ("src/corsi/adapters/workers/client.py", "adapters.workers.jiuwenswarm.worker"),
        ("src/corsi/adapters/workers/client.py", "adapters.workers.liteagent.worker"),
        ("src/corsi/adapters/workers/isolated/cli.py", "adapters.workers.continuous_session.drivers.jiuwenswarm"),
        ("src/corsi/run/harness.py", "adapters.workers.jiuwenswarm.worker"),
        ("src/corsi/run/broker_environment.py", "adapters.targets.harness.liteagent"),
        ("src/corsi/run/swebench_reference.py", "adapters.benchmarks.swebench.data"),
        ("src/corsi/views/swebench_reference.py", "adapters.benchmarks.swebench.official"),
        ("src/corsi/reports/swebench_evolution_summary.py", "adapters.benchmarks.swebench.official"),
        ("src/corsi/reports/swebench_pilot.py", "adapters.benchmarks.swebench"),
        ("src/corsi/reports/verify_experiment_pair.py", "adapters.benchmarks.searchqa.data"),
    }
)
_CROSS_LAYER_FORBIDDEN = ("examples", "tests")
_RECIPE_FORBIDDEN_RE = re.compile(r"(?:^|[\s:/'\"])(?:examples|tests)(?:\.[A-Za-z_]|/)")
_ALGO_MOD_REF_RE = re.compile(r"\blibrary\.algorithms\.[A-Za-z_][A-Za-z0-9_.]*")
ALGORITHM_ORPHAN_ALLOWLIST = frozenset(
    {
        # Retained for archived hybrid coevolution reproduction under docs/research/hybrid_coevolution/.
        "library/algorithms/model_harness_rsi/operators/optimize/component_rca.py",
    }
)


def _imported_targets(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module
            for alias in node.names:
                if alias.name != "*":
                    yield node.lineno, f"{node.module}.{alias.name}"


def _is_allowlisted(rel, target, allowlist=None):
    entries = LAYER_ALLOWLIST if allowlist is None else allowlist
    for allowed_rel, prefix in entries:
        if rel == allowed_rel and (target == prefix or target.startswith(prefix + ".")):
            return True
    return False


def _matches_prefix(target, prefixes):
    return any(target == p or target.startswith(p + ".") for p in prefixes)


def layer_diagnostics(root):
    issues = []
    corsi_root = root / "src" / "corsi"
    if corsi_root.is_dir():
        for path in sorted(corsi_root.rglob("*.py")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError:
                continue
            rel_parts = path.relative_to(corsi_root).parts
            layer = rel_parts[0] if len(rel_parts) > 1 else ""
            forbidden = LAYER_FORBIDDEN.get(layer, ())
            reported_layer = set()
            reported_adapter_lines = set()
            reported_cross = set()
            for lineno, target in _imported_targets(tree):
                if forbidden and _matches_prefix(target, forbidden) and not _is_allowlisted(rel, target):
                    key = (lineno, target)
                    if key not in reported_layer:
                        reported_layer.add(key)
                        issues.append(f"{rel}:{lineno} LAYER_BOUNDARY {layer} 层禁止反向引用 {target}")
                if (target == "adapters" or target.startswith("adapters.")) and not _is_allowlisted(
                    rel, target, ADAPTER_REVERSE_ALLOWLIST
                ):
                    if lineno not in reported_adapter_lines:
                        reported_adapter_lines.add(lineno)
                        issues.append(
                            f"{rel}:{lineno} LAYER_BOUNDARY src/corsi 禁止新增反向引用顶层 adapters：{target}"
                        )
                if _matches_prefix(target, _CROSS_LAYER_FORBIDDEN):
                    key = (lineno, target)
                    if key not in reported_cross:
                        reported_cross.add(key)
                        issues.append(f"{rel}:{lineno} LAYER_BOUNDARY src/corsi 层禁止反向引用 {target}")

    library_dir = root / "library"
    if library_dir.is_dir():
        for path in sorted(library_dir.rglob("*.py")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError:
                continue
            reported = set()
            for lineno, target in _imported_targets(tree):
                if _matches_prefix(target, _CROSS_LAYER_FORBIDDEN):
                    key = (lineno, target)
                    if key not in reported:
                        reported.add(key)
                        issues.append(f"{rel}:{lineno} LAYER_BOUNDARY library 层禁止反向引用 {target}")
    return issues


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的登记名：{key}")
        result[key] = value
    return result


def example_diagnostics(root):
    import yaml
    from markdown_it import MarkdownIt

    parser = MarkdownIt("commonmark").enable("table")
    examples = root / "examples"
    catalog = root / "config/official_cases.json"
    tracked = git_paths(root, "ls-files", "--cached", "--", "examples")
    if not tracked and not examples.exists() and not catalog.exists():
        return []
    issues = []
    dirs = {path.relative_to(examples).parts[0] for path in tracked
            if len(path.relative_to(examples).parts) > 1}
    for name in sorted(dirs):
        if not (examples / name / "README.md").is_file():
            issues.append(f"examples/{name}/README.md EXAMPLE_README 缺少案例说明")

    index = examples / "README.md"
    if not index.is_file():
        issues.append("examples/README.md EXAMPLE_INDEX 缺少案例索引")
    else:
        for line, href in document_links(parser.parse(index.read_text())):
            url = urlsplit(href)
            if url.scheme or url.netloc:
                continue
            target = (examples / unquote(url.path)).resolve() if url.path else index
            valid = target.is_relative_to(root) and target.exists()
            if valid and url.fragment and target.suffix.lower() == ".md":
                valid = unquote(url.fragment) in heading_ids(parser.parse(target.read_text()))
            if not valid:
                issues.append(f"examples/README.md:{line} EXAMPLE_INDEX 无效链接：{href}")

    try:
        entries = json.loads(catalog.read_text(), object_pairs_hook=unique_keys)
        if not isinstance(entries, dict):
            raise ValueError("需要 JSON 对象")
        for section in ("configurations", "artifacts", "models"):
            if section == "models" and section not in entries:
                continue
            mapping = entries.get(section)
            if not isinstance(mapping, dict):
                raise ValueError(f"{section} 需要名称到路径的映射")
            for name, filename in mapping.items():
                try:
                    if not isinstance(filename, str) or Path(filename).is_absolute():
                        raise ValueError("需要仓内相对路径")
                    path = (root / filename).resolve()
                    if not path.is_relative_to(root) or path.suffix.lower() not in (".yml", ".yaml"):
                        raise ValueError("需要仓内 YAML 文件")
                    doc = yaml.safe_load(path.read_text())
                    if not isinstance(doc, dict):
                        raise ValueError("需要 YAML 映射")
                    if section == "artifacts":
                        if "runner" in doc:
                            runner_module = root / "apps/rsi_lab/tools/rsi_lab_cannbench.py"
                            runner = runpy.run_path(str(runner_module))["RUNNER"]
                            if doc["runner"] != runner:
                                raise ValueError(f"未知 runner：{doc['runner']}")
                        else:
                            recipe = (path.parent / doc.get("recipe", "recipe.yaml")).resolve()
                            if (not recipe.is_relative_to(path.parent) or not recipe.is_file()
                                    or recipe.suffix not in (".yaml", ".yml")):
                                raise ValueError(f"无法定位模板配方：{recipe}")
                    elif section == "models":
                        runner_module = root / "apps/rsi_lab/tools/rsi_lab_local_model.py"
                        if not runner_module.is_file():
                            raise ValueError("缺少 apps/rsi_lab/tools/rsi_lab_local_model.py")
                        namespace = runpy.run_path(str(runner_module))
                        parse_fn = namespace.get("parse_model_manifest")
                        builtin_runners = namespace.get("BUILTIN_RUNNERS")
                        if not callable(parse_fn) or not isinstance(builtin_runners, dict):
                            raise ValueError("rsi_lab_local_model.py 缺少清单校验入口或 BUILTIN_RUNNERS")
                        parse_fn(path, doc)
                        runner_id = doc.get("runner")
                        runner_file = builtin_runners.get(runner_id)
                        if not isinstance(runner_file, str) or not runner_file:
                            raise ValueError(f"未知 model runner：{runner_id}")
                        if not runner_module.with_name(runner_file).is_file():
                            raise ValueError(f"model runner 模块缺失：{runner_file}")
                except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
                    issues.append(f"config/official_cases.json EXAMPLE_CONFIG {section}.{name} → {filename}：{exc}")
    except (OSError, ValueError) as exc:
        issues.append(f"config/official_cases.json EXAMPLE_CONFIG {exc}")
    return issues


def resource_manifest_diagnostics(root):
    import yaml

    from corsi.agents.components import CATEGORIES

    issues = []
    agents_dir = root / "src/corsi/agents"
    for manifest in sorted(agents_dir.rglob("resources.yaml")):
        rel = manifest.relative_to(root).as_posix()
        try:
            doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or not doc:
                raise ValueError("需要非空 YAML 映射")
            for harness_name, categories in doc.items():
                if not isinstance(categories, dict):
                    raise ValueError(f"{harness_name} 需要类别映射")
                unknown = sorted(set(categories) - CATEGORIES)
                if unknown:
                    allowed = ", ".join(sorted(CATEGORIES))
                    unknown_text = ", ".join(unknown)
                    issues.append(
                        f"{rel} RESOURCE_CATEGORY {harness_name} 含未登记类别：{unknown_text}（允许：{allowed}）"
                    )
        except (OSError, ValueError, yaml.YAMLError) as exc:
            issues.append(f"{rel} RESOURCE_CATEGORY {exc}")
    return issues


def _iter_yaml_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _iter_yaml_strings(item)
    elif isinstance(value, dict):
        for val in value.values():
            yield from _iter_yaml_strings(val)


def algorithm_recipe_diagnostics(root):
    import yaml

    from corsi.orchestration.scope_limit import validate_scope_limit_declaration

    issues = []
    algo_dir = root / "library/algorithms"
    if not algo_dir.is_dir():
        return issues
    for recipe in sorted(algo_dir.glob("*/recipe.yaml")):
        rel = recipe.relative_to(root).as_posix()
        try:
            doc = yaml.safe_load(recipe.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or "scope_limit" not in doc:
                raise ValueError("缺少顶层 scope_limit 声明")
            validate_scope_limit_declaration(doc["scope_limit"], source=rel)
            for text in _iter_yaml_strings(doc):
                if _RECIPE_FORBIDDEN_RE.search(text):
                    issues.append(f"{rel} ALGORITHM_LAYER_BOUNDARY 算法配方禁止引用上层路径：{text}")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            issues.append(f"{rel} ALGORITHM_SCOPE_LIMIT {exc}")
    return issues


def _resolved_module_imports(tree, rel):
    pkg_parts = rel.removeprefix("src/").removesuffix(".py").split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.level - 1 > len(pkg_parts):
                    continue
                base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                mod = ".".join([*base_parts, *node.module.split(".")]) if node.module else ".".join(base_parts)
            elif node.module:
                mod = node.module
            else:
                continue
            yield mod
            for alias in node.names:
                if alias.name != "*":
                    yield f"{mod}.{alias.name}" if mod else alias.name


def _references_module(refs_by_file, rel, mod):
    mod_prefix = mod + "."
    for other_rel, refs in refs_by_file.items():
        if other_rel == rel:
            continue
        if mod in refs or any(ref.startswith(mod_prefix) for ref in refs):
            return True
    return False


def _collect_algo_refs_from_file(path, root_resolved):
    rel = path.resolve().relative_to(root_resolved).as_posix()
    text = path.read_text(encoding="utf-8", errors="ignore")
    refs = {match.rstrip(".") for match in _ALGO_MOD_REF_RE.findall(text)}
    if path.suffix == ".py":
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError:
            tree = None
        if tree is not None:
            refs.update(_resolved_module_imports(tree, rel))
    return rel, refs


def _collect_algorithm_refs(root):
    refs_by_file = {}
    root_resolved = root.resolve()
    for base_name in ("src/corsi", "library", "adapters", "config"):
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        for path in base_dir.rglob("*"):
            if "__pycache__" in path.parts or not path.is_file() or path.is_symlink():
                continue
            if path.suffix not in (".py", ".yaml", ".yml", ".json"):
                continue
            rel, refs = _collect_algo_refs_from_file(path, root_resolved)
            refs_by_file[rel] = refs
    for path in _runnable_example_configs(root):
        if not path.is_file() or path.is_symlink():
            continue
        if not path.resolve().is_relative_to(root_resolved):
            continue
        rel, refs = _collect_algo_refs_from_file(path, root_resolved)
        refs_by_file.setdefault(rel, set()).update(refs)
    return refs_by_file


def _is_checked_algo_module(algo_dir, py_file):
    if "__pycache__" in py_file.parts or py_file.is_symlink() or py_file.name == "__init__.py":
        return False
    return not (py_file.parent == algo_dir and py_file.name in {"orchestrator.py", "checkpoint.py"})


def algorithm_orphan_diagnostics(root):
    algo_root = root / "library/algorithms"
    if not algo_root.is_dir():
        return []
    refs_by_file = _collect_algorithm_refs(root)
    resolved_root = root.resolve()
    issues = []
    for algo_dir in sorted(algo_root.iterdir()):
        if not algo_dir.is_dir() or algo_dir.name.startswith("_"):
            continue
        for py_file in sorted(algo_dir.rglob("*.py")):
            if not _is_checked_algo_module(algo_dir, py_file):
                continue
            rel = py_file.resolve().relative_to(resolved_root).as_posix()
            if rel in ALGORITHM_ORPHAN_ALLOWLIST:
                continue
            mod = rel.removesuffix(".py").replace("/", ".")
            if not _references_module(refs_by_file, rel, mod):
                issues.append(f"{rel} ALGORITHM_ORPHAN 算法模块未被任何入口、编排器或注册路径引用")
    return issues


def _runnable_example_configs(root):
    import yaml

    paths = set()
    catalog = root / "config/official_cases.json"
    if catalog.is_file():
        try:
            entries = json.loads(catalog.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            entries = {}
        for filename in (entries.get("configurations") or {}).values():
            if isinstance(filename, str):
                candidate = (root / filename).resolve()
                if candidate.is_file():
                    paths.add(candidate)
        for filename in (entries.get("artifacts") or {}).values():
            if isinstance(filename, str):
                artifact = (root / filename).resolve()
                if artifact.is_file():
                    try:
                        doc = yaml.safe_load(artifact.read_text(encoding="utf-8"))
                    except (OSError, yaml.YAMLError):
                        doc = None
                    if isinstance(doc, dict) and "runner" not in doc:
                        recipe = (artifact.parent / doc.get("recipe", "recipe.yaml")).resolve()
                        if recipe.is_file():
                            paths.add(recipe)
    examples_root = root / "examples"
    if not examples_root.is_dir():
        return sorted(paths)
    excluded_dirs = {"config", "seed"}
    for candidate in sorted(examples_root.rglob("*.y*ml")):
        if not candidate.is_file() or candidate.suffix.lower() not in (".yaml", ".yml"):
            continue
        if (
            candidate.name in ("rsi-lab-artifact.yaml", "rsi-lab-model.yaml")
            or candidate.name.endswith(".example.yaml")
        ):
            continue
        rel_parts = candidate.relative_to(examples_root).parts[:-1]
        if any(part in excluded_dirs or part.startswith("workspace_seed") for part in rel_parts):
            continue
        paths.add(candidate.resolve())
    return sorted(paths)


_REMOVED_TOP_LEVEL_KEYS = (
    "schema_version",
    "agent",
    "training",
    "mode",
    "system_prompt",
    "evolution",
    "benchmark",
    "extends",
    "artifact_stores",
    "transfer_from",
    "transfer_resources",
    "transfer_method",
)


def example_config_semantic_diagnostics(root):
    import yaml

    from corsi.agents.jiuwenswarm import source as jws_source
    from corsi.agents.jiuwenswarm.source import build
    from corsi.run.config import load_config
    from corsi.substrate.configuration import format_warning

    issues = []
    orig_load, orig_base = jws_source.load_environment, build.baseline_files

    def _offline_load_env(path):
        if Path(path).exists():
            return orig_load(path)
        return {"files_sha256": "lint-fixture"}

    def _offline_baseline_files(*args):
        if args and Path(args[0]).exists():
            return orig_base(*args)
        return {path: {} for path in jws_source.declared_behavior_sources()}

    jws_source.load_environment = _offline_load_env
    build.baseline_files = _offline_baseline_files
    try:
        for path in _runnable_example_configs(root):
            rel = path.relative_to(root).as_posix()
            try:
                raw_mapping = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(raw_mapping, dict):
                    forbidden = [key for key in _REMOVED_TOP_LEVEL_KEYS if key in raw_mapping]
                    if forbidden:
                        issues.append(
                            f"{rel} EXAMPLE_CONFIG_SEMANTIC Removed top-level keys must not appear: "
                            f"{', '.join(forbidden)}"
                        )
                        continue
                loaded = load_config(path, components=False)
                for warning in loaded.warnings:
                    issues.append(f"{rel} EXAMPLE_CONFIG_SEMANTIC {format_warning(warning)}")
            except Exception as exc:
                issues.append(f"{rel} EXAMPLE_CONFIG_SEMANTIC {exc}")
    finally:
        jws_source.load_environment = orig_load
        build.baseline_files = orig_base
    return issues


def retired_directory_diagnostics(root):
    issues = []
    retired_rules = (
        (
            "experiments",
            "experiments/ RETIRED_DIRECTORY 顶层 experiments/ 已退役，"
            "公开配方请置于 examples/，专项验收置于 tests/acceptance/，通用说明置于 docs/",
        ),
        (
            "docs/research",
            "docs/research/ RETIRED_DIRECTORY docs/research/ 已退役，"
            "案例说明请置于 examples/，专项验收置于 tests/acceptance/，通用说明置于 docs/",
        ),
    )
    for rel, message in retired_rules:
        retired = root / rel
        tracked = set()
        if (root / ".git").exists():
            tracked = git_paths(root, "ls-files", "--cached", "--", rel) - git_paths(
                root, "ls-files", "--deleted", "--", rel
            )
        has_files = retired.is_file() or (retired.is_dir() and any(retired.rglob("*")))
        if has_files or tracked:
            issues.append(message)
    return issues


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--arch-only",
        action="store_true",
        help="Run architecture, layering, and contract diagnostics only.",
    )
    cli.add_argument("paths", nargs="*", type=Path)
    args = cli.parse_args()
    if args.arch_only:
        issues = layer_diagnostics(ROOT)
        issues.extend(algorithm_recipe_diagnostics(ROOT))
        issues.extend(algorithm_orphan_diagnostics(ROOT))
        issues.extend(resource_manifest_diagnostics(ROOT))
    else:
        target_paths = {p.resolve() for p in args.paths} or None
        issues = diagnostics(ROOT, target_paths)
        issues.extend(reference_diagnostics(ROOT, target_paths))
        issues.extend(instruction_diagnostics(ROOT))
        issues.extend(example_diagnostics(ROOT))
        issues.extend(example_config_semantic_diagnostics(ROOT))
        issues.extend(layer_diagnostics(ROOT))
        issues.extend(resource_manifest_diagnostics(ROOT))
        issues.extend(algorithm_recipe_diagnostics(ROOT))
        issues.extend(algorithm_orphan_diagnostics(ROOT))
        issues.extend(retired_directory_diagnostics(ROOT))
    logging.basicConfig(stream=sys.stdout, format="%(message)s")
    for issue in issues:
        logging.error("%s", issue)
    raise SystemExit(bool(issues))
