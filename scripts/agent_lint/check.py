"""Check local Markdown section references in developer instructions."""

import argparse
import ast
import hashlib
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
    "corsi/harness/AGENTS.md",
    "corsi/harness/CLAUDE.md",
    ".agents/skills",
    ".agents/agent-docs",
    "plugins/rsi-lab/skills",
)
SKILL_PREFIXES = (".agents/skills/", "plugins/rsi-lab/skills/")
REF_PREFIXES = (
    "corsi/",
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
    r"(?<![A-Za-z0-9_./(\"-])((?:corsi|examples|scripts|docs|tests|\.agents/agent-docs)"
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
        "corsi/harness/AGENTS.md",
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
    py_file = root / Path(*parts[:-1], parts[-1] + ".py")
    if py_file.is_file():
        return py_file
    pkg_init = root / Path(*parts, "__init__.py")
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
    for rel in ("CLAUDE.md", "corsi/harness/CLAUDE.md"):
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
    "contracts": (
        "corsi.substrate",
        "corsi.kernel",
        "corsi.algorithm",
        "corsi.orchestration",
        "corsi.harness",
        "corsi.adapters",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "substrate": (
        "corsi.kernel",
        "corsi.algorithm",
        "corsi.orchestration",
        "corsi.harness",
        "corsi.adapters",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "kernel": (
        "corsi.algorithm",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "algorithm": (
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "orchestration": (
        "corsi.algorithm",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "harness": (
        "corsi.algorithm",
        "corsi.orchestration",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.report",
    ),
    "adapters": (
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
    ),
    "application": (
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
        "corsi.adapters.benchmark.swebench",
        "corsi.adapters.target.games",
    ),
    "cli": ("corsi.lab", "corsi.mcp"),
    "lab": ("corsi.cli", "corsi.mcp"),
    "mcp": ("corsi.cli", "corsi.lab"),
    "report": (
        "corsi.algorithm",
        "corsi.orchestration",
        "corsi.harness",
        "corsi.adapters",
        "corsi.application",
        "corsi.cli",
        "corsi.lab",
        "corsi.mcp",
    ),
}
LAYER_ALLOWLIST: set[tuple[str, str]] = set()
ALGORITHM_LITERAL_FORBIDDEN_LAYERS = ("kernel", "orchestration")
_CROSS_LAYER_FORBIDDEN = ("examples", "tests")
_RECIPE_FORBIDDEN_RE = re.compile(r"(?:^|[\s:/'\"])(?:examples|tests)(?:\.[A-Za-z_]|/)")
_ALGO_MOD_REF_RE = re.compile(r"\bcorsi\.algorithm\.[A-Za-z_][A-Za-z0-9_.]*")
ALGORITHM_ORPHAN_ALLOWLIST = frozenset(
    {
        # Retained for archived hybrid coevolution reproduction under tests/acceptance/hybrid_coevolution/.
        "corsi/algorithm/model_harness_rsi/operators/optimize/component_rca.py",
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
    corsi_root = root / "corsi"
    if not corsi_root.is_dir():
        return []
    issues = []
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
        reported = set()
        for lineno, target in _imported_targets(tree):
            if forbidden and _matches_prefix(target, forbidden) and not _is_allowlisted(rel, target):
                key = (lineno, target)
                if key not in reported:
                    reported.add(key)
                    issues.append(f"{rel}:{lineno} LAYER_BOUNDARY {layer} 层禁止反向引用 {target}")
            if _matches_prefix(target, _CROSS_LAYER_FORBIDDEN):
                key = (lineno, target)
                if key not in reported:
                    reported.add(key)
                    issues.append(f"{rel}:{lineno} LAYER_BOUNDARY corsi 层禁止反向引用 {target}")
        if layer in ALGORITHM_LITERAL_FORBIDDEN_LAYERS:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value.startswith("corsi.algorithm.")
                ):
                    key = (node.lineno, node.value)
                    if key not in reported:
                        reported.add(key)
                        issues.append(
                            f"{rel}:{node.lineno} LAYER_BOUNDARY {layer} 层禁止硬编码具体算法路径 {node.value}"
                        )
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
    catalog = root / "corsi/application/catalog/catalog.yaml"
    tracked = git_paths(root, "ls-files", "--cached", "--others", "--exclude-standard", "--", "examples")
    tracked -= git_paths(root, "ls-files", "--deleted", "--", "examples")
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

    class _UniqueYamlLoader(yaml.SafeLoader):
        pass

    def _construct_unique_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ValueError(f"重复的登记名：{key}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _UniqueYamlLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_unique_mapping,
    )

    try:
        loader = _UniqueYamlLoader(catalog.read_text(encoding="utf-8"))
        try:
            entries = loader.get_single_data()
        finally:
            loader.dispose()
        if not isinstance(entries, dict):
            raise ValueError("需要 YAML 映射")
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
                            runner_module = root / "corsi/lab/tools/rsi_lab_cannbench.py"
                            runner = runpy.run_path(str(runner_module))["RUNNER"]
                            if doc["runner"] != runner:
                                raise ValueError(f"未知 runner：{doc['runner']}")
                        else:
                            recipe = (path.parent / doc.get("recipe", "recipe.yaml")).resolve()
                            if (not recipe.is_relative_to(path.parent) or not recipe.is_file()
                                    or recipe.suffix not in (".yaml", ".yml")):
                                raise ValueError(f"无法定位模板配方：{recipe}")
                    elif section == "models":
                        runner_module = root / "corsi/lab/tools/rsi_lab_local_model.py"
                        if not runner_module.is_file():
                            raise ValueError("缺少 corsi/lab/tools/rsi_lab_local_model.py")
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
                    issues.append(
                        f"corsi/application/catalog/catalog.yaml EXAMPLE_CONFIG {section}.{name} → {filename}：{exc}"
                    )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        issues.append(f"corsi/application/catalog/catalog.yaml EXAMPLE_CONFIG {exc}")
    return issues


def resource_manifest_diagnostics(root):
    import yaml

    from corsi.harness.components import CATEGORIES

    issues = []
    agents_dir = root / "corsi/harness"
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
    algo_dir = root / "corsi/algorithm"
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
    pkg_parts = rel.removesuffix(".py").split("/")[:-1]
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
    base_dir = root / "corsi"
    if base_dir.is_dir():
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
    return not (py_file.parent == algo_dir and py_file.name in {"orchestrator.py", "checkpoint.py", "manifest.py"})


def algorithm_orphan_diagnostics(root):
    algo_root = root / "corsi/algorithm"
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
    catalog = root / "corsi/application/catalog/catalog.yaml"
    if catalog.is_file():
        try:
            entries = yaml.safe_load(catalog.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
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
    excluded_dirs = {"config", "seed", "docker"}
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

    from corsi.application.recipe.loader import load_config
    from corsi.harness.jiuwenswarm import source as jws_source
    from corsi.harness.jiuwenswarm.source import build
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


_FORBIDDEN_VENDOR_SDK_IMPORTS = frozenset(
    {
        "openai_codex",
        "claude_agent_sdk",
        "deepseek_harness_sdk",
        "codex_cli_bin",
    }
)
_FORBIDDEN_VENDOR_SDK_DEPS = frozenset(
    {
        "openai-codex",
        "claude-agent-sdk",
        "deepseek-harness-sdk",
    }
)
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)")
_DOCKER_FROM_FRAMEWORK_RE = re.compile(r"^\s*FROM\s+(?:--[^\s]+\s+)*framework(?::|\s|@|$)", re.IGNORECASE)
_RUNTIME_DOCKER_PATH = "containers"
_ALLOWED_CONTAINERS_FILES = frozenset({"README.md"})
_ALLOWED_HARNESS_TRANSPORTS = frozenset({"acp", "command"})
_RETIRED_BROKER_HARNESS_KWARGS = frozenset(
    {
        "container_entry",
        "archived_container_entries",
        "container_validate",
        "container_worker_entry",
        "broker_capabilities",
        "broker_startup_capabilities",
        "broker_worker_capabilities",
        "broker_worker",
        "jev_service_capability",
        "chat_sse_capability",
        "workspace_entry",
        "workspace_validate",
        "workspace_patch_stop",
        "scoreable_execution_timeout",
        "workspace_retry",
        "workspace_round_interrupted",
        "session_driver",
    }
)
_RETIRED_BROKER_PATHS = (
    "corsi/substrate/container",
    "corsi/adapters/target/harness",
    "corsi/substrate/sandbox/broker.py",
    "corsi/substrate/sandbox/broker.yaml",
    "corsi/substrate/sandbox/local_broker.py",
    "corsi/substrate/sandbox/service.py",
    "corsi/adapters/shared/broker_task.py",
    "corsi/adapters/shared/experiment_broker.py",
    "corsi/harness/transport/sdk.py",
    "corsi/kernel/dispatch/broker_env.py",
    "corsi/application/broker_environment.py",
    "corsi/adapters/worker/container.py",
    "corsi/adapters/worker/jiuwenswarm/session.py",
    "corsi/adapters/worker/continuous_session/container.py",
    "corsi/adapters/worker/continuous_session/sandbox_session.py",
    "corsi/harness/codex/runtime/run_agent.py",
    "corsi/adapters/benchmark/games/werewolf/context/game/codex_conversation.py",
    "corsi/adapters/benchmark/games/werewolf/context/game/codex_text_gateway.py",
)
_RETIRED_IMAGE_ALIAS_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(corsi-(?:codex|claude|dsh|pi|jiuwenswarm|corsi))(?![A-Za-z0-9_-])"
)


def _load_toml(path):
    import tomllib

    if not path.is_file():
        return None, None
    raw = path.read_text(encoding="utf-8")
    return raw, tomllib.loads(raw)


def _find_line(text, needle):
    for lineno, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return lineno
    return 1


def _normalize_pkg_name(raw_dep):
    match = _DEP_NAME_RE.match(raw_dep)
    if match is None:
        return ""
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def _is_corsi_import(target):
    return target == "corsi" or target.startswith("corsi.")


_CORSI_DASH_M_RE = re.compile(r"-m\s+corsi(?:\.|\b)")


def _check_container_exec_ast(tree, rel):
    issues = []
    reported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _CORSI_DASH_M_RE.search(node.value):
                key = (node.lineno, "-m corsi")
                if key not in reported:
                    reported.add(key)
                    issues.append(
                        f"{rel}:{node.lineno} ZERO_CORSI_IN_CONTAINER 禁止容器命令字符串调用 -m corsi*"
                    )
        elif isinstance(node, ast.JoinedStr):
            joined = "".join(
                part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            if _CORSI_DASH_M_RE.search(joined):
                key = (node.lineno, "-m corsi")
                if key not in reported:
                    reported.add(key)
                    issues.append(
                        f"{rel}:{node.lineno} ZERO_CORSI_IN_CONTAINER 禁止容器 f-string 调用 -m corsi*"
                    )
        elif isinstance(node, (ast.Tuple, ast.List)):
            elts = node.elts
            for cur, nxt in zip(elts, elts[1:], strict=False):
                is_dash_m = isinstance(cur, ast.Constant) and cur.value == "-m"
                is_corsi_mod = (
                    isinstance(nxt, ast.Constant)
                    and isinstance(nxt.value, str)
                    and (nxt.value == "corsi" or nxt.value.startswith("corsi."))
                )
                if is_dash_m and is_corsi_mod:
                    key = (cur.lineno, nxt.value)
                    if key not in reported:
                        reported.add(key)
                        issues.append(
                            f"{rel}:{cur.lineno} ZERO_CORSI_IN_CONTAINER 禁止容器命令序列调用 -m {nxt.value}"
                        )
    return issues


def _extract_string_constant(tree, target_name):
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == target_name for t in node.targets):
                value = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == target_name:
                value = node.value
        if value is not None:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.lineno, value.value
            return node.lineno, None
    return None, None


def _is_env_home_subscript(target):
    if not isinstance(target, ast.Subscript):
        return False
    is_env = isinstance(target.value, ast.Name) and target.value.id == "env"
    is_home = isinstance(target.slice, ast.Constant) and target.slice.value == "HOME"
    return is_env and is_home


def _dict_has_home_key(node):
    if not isinstance(node, ast.Dict):
        return False
    return any(isinstance(k, ast.Constant) and k.value == "HOME" for k in node.keys)


def _assign_targets_and_value(stmt):
    if isinstance(stmt, ast.Assign):
        return stmt.targets, stmt.value
    if isinstance(stmt, ast.AnnAssign):
        return [stmt.target], stmt.value
    return (), None


def _assigns_env_home(stmt):
    targets, value = _assign_targets_and_value(stmt)
    for target in targets:
        if _is_env_home_subscript(target):
            return True
        if isinstance(target, ast.Name) and target.id == "env" and _dict_has_home_key(value):
            return True
    return False


def _rebinds_env_without_home(stmt):
    targets, value = _assign_targets_and_value(stmt)
    for target in targets:
        if isinstance(target, ast.Name) and target.id == "env" and not _dict_has_home_key(value):
            return True
    return False


def _is_harness_call(node):
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id == "Harness"
    return isinstance(node.func, ast.Attribute) and node.func.attr == "Harness"


def _dynamic_vendor_imports(tree):
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func_name = None
        if isinstance(node.func, ast.Name) and node.func.id == "__import__":
            func_name = "__import__"
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
            func_name = "import_module"
        if func_name is None:
            continue
        first_arg = node.args[0]
        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
            root_pkg = first_arg.value.split(".", 1)[0]
            if root_pkg in _FORBIDDEN_VENDOR_SDK_IMPORTS:
                hits.append((node.lineno, first_arg.value))
    return hits


def vendor_sdk_import_diagnostics(root):
    """Forbid direct vendor SDK imports in corsi/ and dependencies in pyproject.toml."""
    issues = []
    corsi_root = root / "corsi"
    if corsi_root.is_dir():
        for path in sorted(corsi_root.rglob("*.py")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError:
                continue
            reported = set()
            for lineno, target in (*_imported_targets(tree), *_dynamic_vendor_imports(tree)):
                root_pkg = target.split(".", 1)[0]
                if root_pkg in _FORBIDDEN_VENDOR_SDK_IMPORTS and (lineno, root_pkg) not in reported:
                    reported.add((lineno, root_pkg))
                    issues.append(
                        f"{rel}:{lineno} ACP_NO_VENDOR_SDK_IMPORT 禁止直接导入厂商 SDK：{target}"
                    )

    pyproject_raw, pyproject = _load_toml(root / "pyproject.toml")
    if pyproject is not None:
        project = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
        dep_groups = [("[project].dependencies", project.get("dependencies") or ())]
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for group, entries in opt_deps.items():
                dep_groups.append((f"[project.optional-dependencies.{group}]", entries or ()))
        pep735_groups = pyproject.get("dependency-groups")
        if isinstance(pep735_groups, dict):
            for group, entries in pep735_groups.items():
                dep_groups.append((f"[dependency-groups.{group}]", entries or ()))
        for section, entries in dep_groups:
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, str):
                    continue
                if _normalize_pkg_name(entry) in _FORBIDDEN_VENDOR_SDK_DEPS:
                    lineno = _find_line(pyproject_raw, entry)
                    issues.append(
                        f"pyproject.toml:{lineno} ACP_NO_VENDOR_SDK_IMPORT "
                        f"禁止在 {section} 中声明厂商 SDK 依赖：{entry}"
                    )
    return issues


def container_no_framework_base_diagnostics(root):
    """Enforce containers/ boundary, forbid FROM framework, and keep Dockerfiles out of corsi/ and wheel."""
    issues = []
    containers_dir = root / _RUNTIME_DOCKER_PATH
    if containers_dir.is_dir():
        for entry in sorted(containers_dir.iterdir()):
            rel = entry.relative_to(root).as_posix()
            if entry.is_dir():
                issues.append(
                    f"{rel} CONTAINER_NO_FRAMEWORK_BASE "
                    "containers/ 只允许放置框架级 *.Dockerfile 与 README.md，案例镜像请置于 examples/<case>/docker/"
                )
                continue
            if entry.name.endswith(".Dockerfile"):
                for lineno, line in enumerate(entry.read_text(encoding="utf-8").splitlines(), 1):
                    if _DOCKER_FROM_FRAMEWORK_RE.match(line):
                        issues.append(
                            f"{rel}:{lineno} CONTAINER_NO_FRAMEWORK_BASE "
                            f"禁止基于 framework 阶段构建镜像：{line.strip()}"
                        )
            elif entry.name not in _ALLOWED_CONTAINERS_FILES:
                issues.append(
                    f"{rel} CONTAINER_NO_FRAMEWORK_BASE "
                    "containers/ 只允许放置框架级 *.Dockerfile 与 README.md"
                )

    corsi_dir = root / "corsi"
    if corsi_dir.is_dir():
        for path in sorted(corsi_dir.rglob("*Dockerfile*")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            issues.append(
                f"{rel}:1 CONTAINER_NO_FRAMEWORK_BASE "
                "禁止在 corsi/ 包内放置 Dockerfile，请移至 containers/ 或 examples/<case>/docker/"
            )

    pyproject_raw, pyproject = _load_toml(root / "pyproject.toml")
    if pyproject is not None:
        force_include = (
            pyproject.get("tool", {})
            .get("hatch", {})
            .get("build", {})
            .get("targets", {})
            .get("wheel", {})
            .get("force-include", {})
        )
        if isinstance(force_include, dict):
            for src, dst in force_include.items():
                if not isinstance(dst, str):
                    continue
                normalized_dst = dst.replace("\\", "/")
                if (
                    "corsi/substrate/container" in normalized_dst
                    or normalized_dst.startswith("containers/")
                ):
                    lineno = _find_line(pyproject_raw, dst)
                    issues.append(
                        f"pyproject.toml:{lineno} CONTAINER_NO_FRAMEWORK_BASE "
                        f"禁止 wheel force-include 打包容器定义目录：{src} -> {dst}"
                    )
    return issues


def zero_corsi_in_container_diagnostics(root):
    """Forbid invoking corsi modules inside container relays, transports, or bridges."""
    issues = []
    for rel_dir in ("corsi/harness/transport", "corsi/substrate/sandbox", "bridges"):
        base_dir = root / rel_dir
        if not base_dir.is_dir():
            continue
        is_bridges = rel_dir == "bridges"
        for path in sorted(base_dir.rglob("*.py")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError:
                continue
            issues.extend(_check_container_exec_ast(tree, rel))
            if is_bridges:
                reported = set()
                for lineno, target in _imported_targets(tree):
                    if _is_corsi_import(target) and (lineno, target) not in reported:
                        reported.add((lineno, target))
                        issues.append(
                            f"{rel}:{lineno} ZERO_CORSI_IN_CONTAINER bridges/ 禁止导入 corsi：{target}"
                        )

    relay_path = root / "corsi/substrate/sandbox/mcp_relay.py"
    if relay_path.is_file():
        rel = relay_path.relative_to(root).as_posix()
        try:
            relay_tree = ast.parse(relay_path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            relay_tree = None
        if relay_tree is not None:
            script_lineno, script_text = _extract_string_constant(relay_tree, "STANDALONE_FIFO_RELAY_SCRIPT")
            if script_lineno is not None and script_text is None:
                issues.append(
                    f"{rel}:{script_lineno} ZERO_CORSI_IN_CONTAINER "
                    "STANDALONE_FIFO_RELAY_SCRIPT 必须是字符串常量，禁止动态构造"
                )
            elif script_text is not None:
                try:
                    script_tree = ast.parse(script_text, filename=f"{rel}:STANDALONE_FIFO_RELAY_SCRIPT")
                except SyntaxError as exc:
                    issues.append(
                        f"{rel}:{script_lineno} ZERO_CORSI_IN_CONTAINER "
                        f"STANDALONE_FIFO_RELAY_SCRIPT 语法错误：{exc}"
                    )
                else:
                    reported = set()
                    for inner_lineno, target in _imported_targets(script_tree):
                        if _is_corsi_import(target) and (inner_lineno, target) not in reported:
                            reported.add((inner_lineno, target))
                            lineno = script_lineno + inner_lineno - 1
                            issues.append(
                                f"{rel}:{lineno} ZERO_CORSI_IN_CONTAINER "
                                f"STANDALONE_FIFO_RELAY_SCRIPT 禁止导入 corsi：{target}"
                            )
    return issues


def _check_harness_registry(registry_path, root):
    if not registry_path.is_file():
        return []
    rel = registry_path.relative_to(root).as_posix()
    try:
        tree = ast.parse(registry_path.read_text(encoding="utf-8"), filename=rel)
    except SyntaxError:
        return []
    issues = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Harness":
            for stmt in node.body:
                is_transport_ann = (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "transport"
                )
                is_session_driver_ann = (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "session_driver"
                )
                if is_session_driver_ann:
                    issues.append(
                        f"{rel}:{stmt.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
                        "Harness 禁止保留已退役 session_driver 字段"
                    )
                if is_transport_ann and stmt.value is not None:
                    valid = (
                        isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                        and stmt.value.value in _ALLOWED_HARNESS_TRANSPORTS
                    )
                    if not valid:
                        issues.append(
                            f"{rel}:{stmt.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
                            f"Harness.transport 默认值仅允许 acp/command，禁止：{ast.unparse(stmt.value)}"
                        )
    for val_node in ast.walk(tree):
        if not _is_harness_call(val_node):
            continue
        for kw in val_node.keywords:
            if kw.arg == "transport":
                valid = (
                    isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and kw.value.value in _ALLOWED_HARNESS_TRANSPORTS
                )
                if not valid:
                    issues.append(
                        f"{rel}:{kw.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
                        f"Harness transport 仅允许 acp/command，禁止：{ast.unparse(kw.value)}"
                    )
            elif kw.arg in _RETIRED_BROKER_HARNESS_KWARGS:
                issues.append(
                    f"{rel}:{kw.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
                    f"Harness 禁止使用已退役 Broker 参数：{kw.arg}"
                )
    return issues


def _invalidates_env_home(stmt):
    if isinstance(stmt, ast.Delete):
        if any(_is_env_home_subscript(target) for target in stmt.targets):
            return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "env"
        ):
            if call.func.attr == "clear":
                return True
            first_arg = call.args[0] if call.args else None
            if call.func.attr == "pop" and isinstance(first_arg, ast.Constant) and first_arg.value == "HOME":
                return True
    return False


def _check_spawn_spec_home(specs_path, root):
    if not specs_path.is_file():
        return []
    rel = specs_path.relative_to(root).as_posix()
    try:
        tree = ast.parse(specs_path.read_text(encoding="utf-8"), filename=rel)
    except SyntaxError:
        return []
    target_fn = None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "build_acp_spawn_spec":
            target_fn = node
            break
    if target_fn is None:
        return [
            f"{rel}:1 ACP_UNIFIED_HARNESS_CONTRACT 缺少 build_acp_spawn_spec 定义"
        ]
    home_bound = False
    for stmt in target_fn.body:
        if _assigns_env_home(stmt):
            home_bound = True
        elif _rebinds_env_without_home(stmt) or _invalidates_env_home(stmt):
            home_bound = False
        for inner in ast.walk(stmt):
            if isinstance(inner, ast.Return) and not home_bound:
                return [
                    f"{rel}:{inner.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
                    "build_acp_spawn_spec 存在未绑定 env['HOME'] 的提前返回"
                ]
    if not home_bound:
        return [
            f"{rel}:{target_fn.lineno} ACP_UNIFIED_HARNESS_CONTRACT "
            "build_acp_spawn_spec 必须无条件绑定 env['HOME']"
        ]
    return []


def acp_unified_harness_contract_diagnostics(root):
    """Enforce unified ACP/command Harness registry and unconditional HOME binding."""
    issues = _check_harness_registry(root / "corsi/harness/registry.py", root)
    issues.extend(_check_spawn_spec_home(root / "corsi/harness/transport/specs.py", root))
    return issues


def zero_image_default_recipe_diagnostics(root):
    """Forbid retired fat image aliases across code, compose, plugins, and example YAML files."""
    candidates = []
    compose_file = root / "compose.yaml"
    if compose_file.is_file():
        candidates.append(compose_file)
    for rel_dir in ("corsi", "plugins", "examples"):
        base_dir = root / rel_dir
        if not base_dir.is_dir():
            continue
        allowed_suffixes = (".yaml", ".yml") if rel_dir == "examples" else (".py", ".yaml", ".yml", ".json")
        for path in sorted(base_dir.rglob("*")):
            if "__pycache__" in path.parts or not path.is_file():
                continue
            if path.suffix.lower() in allowed_suffixes:
                candidates.append(path)

    issues = []
    for path in candidates:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in _RETIRED_IMAGE_ALIAS_RE.finditer(line):
                issues.append(
                    f"{rel}:{lineno} ZERO_IMAGE_DEFAULT_RECIPE 禁止引用已退役胖镜像别名：{match.group(1)}"
                )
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
    has_git = (root / ".git").exists()
    for rel, message in retired_rules:
        retired = root / rel
        tracked = set()
        if has_git:
            tracked = git_paths(root, "ls-files", "--cached", "--", rel) - git_paths(
                root, "ls-files", "--deleted", "--", rel
            )
        has_files = retired.is_file() or (retired.is_dir() and any(retired.rglob("*")))
        if has_files or tracked:
            issues.append(message)

    for rel in _RETIRED_BROKER_PATHS:
        retired = root / rel
        tracked = set()
        if has_git:
            tracked = git_paths(root, "ls-files", "--cached", "--", rel) - git_paths(
                root, "ls-files", "--deleted", "--", rel
            )
        if retired.exists() or retired.is_symlink() or tracked:
            issues.append(f"{rel} RETIRED_BROKER_PATHS 已退役 Broker/SDK 路径禁止回归：{rel}")
    return issues


def main() -> int:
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
        issues.extend(vendor_sdk_import_diagnostics(ROOT))
        issues.extend(container_no_framework_base_diagnostics(ROOT))
        issues.extend(zero_corsi_in_container_diagnostics(ROOT))
        issues.extend(acp_unified_harness_contract_diagnostics(ROOT))
        issues.extend(retired_directory_diagnostics(ROOT))
        issues.extend(zero_image_default_recipe_diagnostics(ROOT))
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
        issues.extend(vendor_sdk_import_diagnostics(ROOT))
        issues.extend(container_no_framework_base_diagnostics(ROOT))
        issues.extend(zero_corsi_in_container_diagnostics(ROOT))
        issues.extend(acp_unified_harness_contract_diagnostics(ROOT))
        issues.extend(retired_directory_diagnostics(ROOT))
        issues.extend(zero_image_default_recipe_diagnostics(ROOT))
    logging.basicConfig(stream=sys.stdout, format="%(message)s")
    for issue in issues:
        logging.error("%s", issue)
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
