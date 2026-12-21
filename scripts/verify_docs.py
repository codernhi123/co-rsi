# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate developer docs under docs/ against live code, registries, and CLI."""

from __future__ import annotations

import argparse
import importlib
import inspect
import logging
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)

STALE_PATTERNS = (
    "agent.target.",
    "agent.worker.",
    "agent.backend",
    "agent.environment",
    "evolution.modules",
    "Experiment v3",
    "load_legacy_experiment",
)
YAML_BLOCK_RE = re.compile(r"```(?:yaml|yml)\n(.*?)```", re.S)
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.M)
CATALOG_OP_RE = re.compile(r"^\|\s*(\w+)\s*\|\s*`([^`]+)`\s*\|", re.M)
CATALOG_ORCH_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|", re.M)
FENCE_RE = re.compile(r"```.*?```", re.S)
MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.M)
KEBAB_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.md$")
NUM_PREFIX_RE = re.compile(r"^\d{2}-")
SYMMETRIC_QUADRANTS = ("tutorial", "how-to", "reference", "explanation")
NON_NUMERIC_QUADRANTS = ("how-to", "reference", "explanation")
PARITY_CHECK_QUADRANTS = ("how-to", "explanation")
HOW_TO_DOMAINS = frozenset({"setup", "configure", "operations"})
HOW_TO_VERB_DOMAINS = frozenset({"setup", "operations"})
HOW_TO_ROOT_FILES = frozenset({"README.md", "develop-corsi.md"})
HOW_TO_VERB_PREFIXES = frozenset(
    {
        "install",
        "run",
        "prepare",
        "configure",
        "manage",
        "transfer",
        "branch",
        "hotfix",
        "monitor",
        "develop",
        "use",
        "build",
        "deploy",
        "migrate",
        "debug",
        "test",
        "upgrade",
        "integrate",
        "evaluate",
        "export",
        "setup",
    }
)
MOD_FILE_RE = re.compile(r"\[(src/[^\]]+\.py|adapters/[^\]]+\.py)\]")
CODE_BLOCK_RE = re.compile(r"```python\n(.*?)```", re.S)
SIG_NAME_RE = re.compile(r"^(?:(?:async\s+)?def\s+)?([A-Za-z_][A-Za-z0-9_]*)\((.*)\)$")
EXAMPLE_MARKER_RE = re.compile(r"^(?:最小示例|Minimal example)\s*[:：]", re.M)


def _slugify(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"`", "", text)
    text = re.sub(r"[^\w\u4e00-\u9fff -]", "", text)
    return text.replace(" ", "-")


def _param_names(raw_params: str) -> list[str]:
    names: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in raw_params:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            token = "".join(current).strip()
            current = []
            if token and token not in ("*", "/"):
                names.append(token.split(":", 1)[0].split("=", 1)[0].strip().lstrip("*"))
        else:
            current.append(ch)
    token = "".join(current).strip()
    if token and token not in ("*", "/"):
        names.append(token.split(":", 1)[0].split("=", 1)[0].strip().lstrip("*"))
    return names


def _iter_developer_docs(root: Path) -> list[Path]:
    docs_root = root / "docs"
    if not docs_root.is_dir():
        return []
    files: list[Path] = []
    for name in ("README.md", "README.zh.md", "testing.md"):
        candidate = docs_root / name
        if candidate.is_file():
            files.append(candidate)
    for lang in ("zh", "en"):
        lang_dir = docs_root / lang
        if lang_dir.is_dir():
            files.extend(sorted(lang_dir.rglob("*.md")))
    return files


def _check_links(root: Path, files: list[Path]) -> list[str]:
    errors: list[str] = []
    anchors_cache: dict[Path, set[str]] = {}
    for md in files:
        text = md.read_text(encoding="utf-8")
        rel_md = md.relative_to(root).as_posix()
        for match in LINK_RE.finditer(text):
            href = match.group(1).strip()
            if href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part, _, frag = href.partition("#")
            if not path_part:
                continue
            target = (md.parent / path_part).resolve()
            if not target.exists():
                errors.append(f"{rel_md}: broken link -> {href}")
                continue
            is_api_doc = "/reference/api/" in target.as_posix() or "/reference/modules/" in target.as_posix()
            if frag and target.suffix == ".md" and is_api_doc:
                if target not in anchors_cache:
                    t_text = target.read_text(encoding="utf-8")
                    anchors_cache[target] = {_slugify(h) for h in HEADING_RE.findall(t_text)}
                if frag.lower() not in anchors_cache[target]:
                    errors.append(f"{rel_md}: broken API anchor -> {href}")
    return errors


def _check_legacy_syntax(root: Path, files: list[Path]) -> list[str]:
    errors: list[str] = []
    for md in files:
        rel_md = md.relative_to(root).as_posix()
        if not rel_md.startswith(("docs/zh/", "docs/en/")):
            continue
        text = md.read_text(encoding="utf-8")
        for pat in STALE_PATTERNS:
            if pat in text:
                errors.append(f"{rel_md}: stale legacy reference {pat!r}")
        for blk in YAML_BLOCK_RE.findall(text):
            if re.search(r"^schema_version\s*:", blk, re.M):
                errors.append(f"{rel_md}: YAML block uses removed top-level schema_version:")
            if re.search(r"^benchmark\s*:", blk, re.M):
                errors.append(f"{rel_md}: YAML block uses removed top-level benchmark:")
            if re.search(r"^training\s*:\s*null\b", blk, re.M):
                errors.append(f"{rel_md}: YAML block uses removed top-level training: null")
    return errors


def _check_catalogs_and_support(root: Path) -> list[str]:
    errors: list[str] = []
    from adapters.benchmarks.registry import BENCHMARKS
    from corsi.agents.registry import HARNESSES
    from corsi.kernel.registry import builtin_registry
    from library.common.orchestrators import BUILTINS

    actual_ops = {(e.stage, e.name) for e in builtin_registry().list()}
    actual_orchs = set(BUILTINS.keys())
    algos_dir = root / "library" / "algorithms"
    actual_algos = (
        sorted(p.name for p in algos_dir.iterdir() if p.is_dir() and not p.name.startswith("__"))
        if algos_dir.is_dir()
        else []
    )

    for lang in ("zh", "en"):
        op_doc = root / "docs" / lang / "reference" / "operator-catalog.md"
        if op_doc.is_file():
            doc_ops = set(CATALOG_OP_RE.findall(op_doc.read_text(encoding="utf-8")))
            missing = sorted(actual_ops - doc_ops)
            extra = sorted(doc_ops - actual_ops)
            if missing:
                errors.append(f"docs/{lang}/reference/operator-catalog.md: missing operators {missing}")
            if extra:
                errors.append(f"docs/{lang}/reference/operator-catalog.md: unknown operators {extra}")

        orch_doc = root / "docs" / lang / "reference" / "orchestrator-catalog.md"
        if orch_doc.is_file():
            orch_text = orch_doc.read_text(encoding="utf-8")
            orch_lower = orch_text.lower()
            doc_orchs = set(CATALOG_ORCH_RE.findall(orch_text))
            missing = sorted(actual_orchs - doc_orchs)
            extra = sorted(doc_orchs - actual_orchs)
            if missing:
                errors.append(f"docs/{lang}/reference/orchestrator-catalog.md: missing orchestrators {missing}")
            if extra:
                errors.append(f"docs/{lang}/reference/orchestrator-catalog.md: unknown orchestrators {extra}")
            for algo in actual_algos:
                if algo.lower() not in orch_lower:
                    errors.append(f"docs/{lang}/reference/orchestrator-catalog.md: missing algorithm {algo!r}")

        sc_doc = root / "docs" / lang / "reference" / "supported-components.md"
        if sc_doc.is_file():
            sc_text = sc_doc.read_text(encoding="utf-8")
            for bm in sorted(BENCHMARKS):
                if f"`{bm}`" not in sc_text:
                    errors.append(f"docs/{lang}/reference/supported-components.md: missing benchmark `{bm}`")
            for hr in sorted(HARNESSES):
                if f"`{hr}`" not in sc_text:
                    errors.append(f"docs/{lang}/reference/supported-components.md: missing harness `{hr}`")
    return errors


def _check_cli_coverage(root: Path) -> list[str]:
    errors: list[str] = []
    from corsi.cli import _parser

    parser = _parser()
    usage_match = re.search(r"\{([a-z0-9_,\-\s]+)\}", parser.format_help())
    commands = sorted(item.strip() for item in usage_match.group(1).split(",") if item.strip()) if usage_match else []
    if not commands:
        errors.append("corsi CLI parser: failed to extract top-level subcommands from help text")
        return errors
    for lang in ("zh", "en"):
        cli_doc = root / "docs" / lang / "reference" / "cli.md"
        if not cli_doc.is_file():
            continue
        text = cli_doc.read_text(encoding="utf-8")
        for cmd in commands:
            if f"`corsi {cmd}`" not in text:
                errors.append(f"docs/{lang}/reference/cli.md: missing command `corsi {cmd}`")
    return errors


def _check_class_signature_block(rel_md: str, cls_name: str, obj: type, code: str) -> list[str]:
    errors: list[str] = []
    annotations: dict[str, object] = {}
    for base in obj.__mro__:
        annotations.update(getattr(base, "__annotations__", {}))
    dc_fields = set(getattr(obj, "__dataclass_fields__", {}).keys())

    for raw_line in code.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("@", "class ", "...")):
            continue
        if line.startswith(("def ", "async def ")):
            sig_body = line.removesuffix("...").strip().rstrip(":").strip()
            head = sig_body.split("->", 1)[0].strip()
            sig_m = SIG_NAME_RE.match(head)
            if sig_m:
                mname, raw_p = sig_m.group(1), sig_m.group(2)
                if not hasattr(obj, mname):
                    errors.append(f"{rel_md}: {cls_name}.{mname} missing in source")
                    continue
                member = obj.__dict__.get(mname, getattr(obj, mname))
                raw_fn = member.__func__ if isinstance(member, (classmethod, staticmethod)) else member
                if callable(raw_fn):
                    doc_p = _param_names(raw_p)
                    real_p = list(inspect.signature(raw_fn).parameters.keys())
                    if doc_p != real_p:
                        errors.append(f"{rel_md}: {cls_name}.{mname} params doc={doc_p} != real={real_p}")
            continue
        colon_pos = line.find(":")
        paren_pos = line.find("(")
        if colon_pos != -1 and (paren_pos == -1 or colon_pos < paren_pos):
            fname = line.split(":", 1)[0].strip()
            if fname not in annotations and fname not in dc_fields and not hasattr(obj, fname):
                errors.append(f"{rel_md}: {cls_name}.{fname} missing in source")
    return errors


def _first_signature_block(blk: str) -> str | None:
    marker = EXAMPLE_MARKER_RE.search(blk)
    head = blk[: marker.start()] if marker else blk
    cm = CODE_BLOCK_RE.search(head)
    if not cm:
        return None
    code = cm.group(1).strip()
    first = code.splitlines()[0].strip() if code else ""
    if first.startswith(("import ", "from ")):
        return None
    return code


def _check_api_refs(root: Path) -> list[str]:
    errors: list[str] = []
    for lang in ("zh", "en"):
        api_dir = root / "docs" / lang / "reference" / "api"
        if not api_dir.is_dir():
            continue
        for md in sorted(api_dir.glob("*.md")):
            rel_md = md.relative_to(root).as_posix()
            text = md.read_text(encoding="utf-8")
            for sec in re.split(r"^## ", text, flags=re.M)[1:]:
                header = sec.splitlines()[0].strip()
                m = MOD_FILE_RE.search(header)
                if not m:
                    continue
                src_rel = m.group(1)
                if not (root / src_rel).is_file():
                    errors.append(f"{rel_md}: referenced source missing -> {src_rel}")
                    continue
                mod_name = (
                    src_rel.removeprefix("src/").removesuffix(".py").replace("/__init__", "").replace("/", ".")
                )
                mod_obj = importlib.import_module(mod_name)
                for blk in re.split(r"^### ", sec, flags=re.M)[1:]:
                    sym = blk.splitlines()[0].strip()
                    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", sym):
                        continue
                    if not hasattr(mod_obj, sym):
                        errors.append(f"{rel_md}: symbol {sym} missing from {mod_name}")
                        continue
                    obj = getattr(mod_obj, sym)
                    code = _first_signature_block(blk)
                    if not code:
                        continue
                    if inspect.isclass(obj):
                        errors.extend(_check_class_signature_block(rel_md, sym, obj, code))
                    elif callable(obj):
                        first_line = code.splitlines()[0].strip().rstrip(":").removesuffix("...").strip()
                        head = first_line.split("->", 1)[0].strip()
                        sig_m = SIG_NAME_RE.match(head)
                        if sig_m:
                            doc_p = _param_names(sig_m.group(2))
                            real_p = list(inspect.signature(obj).parameters.keys())
                            if doc_p != real_p:
                                errors.append(f"{rel_md}: {sym} params doc={doc_p} != real={real_p}")
    return errors


def _non_empty_line_count(path: Path) -> int:
    return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())


def _check_navigation_and_stubs(root: Path) -> list[str]:
    errors: list[str] = []
    docs_root = root / "docs"
    for lang, nav_file in (("zh", "README.zh.md"), ("en", "README.md")):
        nav_path = docs_root / nav_file
        ref_nav = docs_root / lang / "reference" / "README.md"
        ref_text = ref_nav.read_text(encoding="utf-8") if ref_nav.is_file() else ""
        nav_text = (nav_path.read_text(encoding="utf-8") if nav_path.is_file() else "") + "\n" + ref_text
        lang_dir = docs_root / lang
        if not lang_dir.is_dir():
            continue
        for md in sorted(lang_dir.rglob("*.md")):
            if md.name == "README.md":
                continue
            rel = md.relative_to(root).as_posix()
            rel_from_lang = md.relative_to(lang_dir).as_posix()
            if "/reference/api/" in rel:
                if f"api/{md.name}" not in ref_text:
                    errors.append(f"{rel}: not linked from docs/{lang}/reference/README.md")
            elif rel_from_lang not in nav_text:
                errors.append(f"{rel}: not linked from {nav_file} or reference/README.md")

    for quadrant in SYMMETRIC_QUADRANTS:
        en_dir = docs_root / "en" / quadrant
        zh_dir = docs_root / "zh" / quadrant
        if not en_dir.is_dir():
            continue
        for md in sorted(en_dir.rglob("*.md")):
            if md.name == "README.md":
                continue
            rel_en = md.relative_to(root).as_posix()
            en_count = _non_empty_line_count(md)
            if en_count < 15:
                errors.append(f"{rel_en}: stub page ({en_count} non-empty lines)")
                continue
            if quadrant in PARITY_CHECK_QUADRANTS and zh_dir.is_dir():
                zh_md = zh_dir / md.relative_to(en_dir)
                if zh_md.is_file():
                    zh_count = _non_empty_line_count(zh_md)
                    if zh_count >= 40 and en_count < int(zh_count * 0.45):
                        errors.append(
                            f"{rel_en}: en mirror severely truncated relative to zh "
                            f"({en_count} vs {zh_count} non-empty lines)"
                        )
    return errors


def _check_file_naming(rel_md: str, name: str, parts: tuple[str, ...]) -> list[str]:
    errors: list[str] = []
    if name != "README.md" and not KEBAB_RE.match(name):
        errors.append(f"{rel_md}: filename must be kebab-case")
    if len(parts) < 3:
        return errors
    quadrant = parts[2]
    is_tutorial_page = quadrant == "tutorial" and name != "README.md"
    if is_tutorial_page and not NUM_PREFIX_RE.match(name):
        errors.append(f"{rel_md}: tutorial filename must start with NN- prefix")
    if quadrant in NON_NUMERIC_QUADRANTS:
        if NUM_PREFIX_RE.match(name):
            errors.append(f"{rel_md}: non-tutorial filename must not use numeric prefix")
        for subdir in parts[3:-1]:
            if NUM_PREFIX_RE.match(subdir):
                errors.append(f"{rel_md}: non-tutorial directory must not use numeric prefix ({subdir!r})")
    if quadrant == "how-to" and name != "README.md":
        if len(parts) == 4 and name in HOW_TO_ROOT_FILES:
            return errors
        if len(parts) != 5:
            errors.append(
                f"{rel_md}: how-to page must live under exactly one domain subdirectory "
                f"({', '.join(sorted(HOW_TO_DOMAINS))})"
            )
            return errors
        domain = parts[3]
        if domain not in HOW_TO_DOMAINS:
            errors.append(
                f"{rel_md}: invalid how-to domain subdirectory {domain!r} "
                f"(allowed: {', '.join(sorted(HOW_TO_DOMAINS))})"
            )
            return errors
        if domain == "configure" and name.startswith("configure-"):
            errors.append(f"{rel_md}: configure/ filename must not repeat 'configure-' prefix")
        elif domain in HOW_TO_VERB_DOMAINS and KEBAB_RE.match(name):
            prefix = name.removesuffix(".md").split("-", 1)[0]
            if prefix not in HOW_TO_VERB_PREFIXES:
                errors.append(f"{rel_md}: how-to filename must start with an approved action verb ({prefix!r})")
    return errors


def _check_style_rules(root: Path, files: list[Path]) -> list[str]:
    errors: list[str] = []
    for md in files:
        rel_md = md.relative_to(root).as_posix()
        if not rel_md.startswith(("docs/zh/", "docs/en/")):
            continue
        parts = md.relative_to(root).parts
        errors.extend(_check_file_naming(rel_md, md.name, parts))

        stripped = FENCE_RE.sub("", md.read_text(encoding="utf-8"))
        headings = MD_HEADING_RE.findall(stripped)
        for level, title in headings:
            if len(level) >= 4:
                errors.append(f"{rel_md}: heading level >= 4 forbidden -> {level} {title.strip()}")

        for line in stripped.splitlines():
            if line.lstrip().startswith("|") and ("✓" in line or "✗" in line):
                errors.append(f"{rel_md}: table uses checkmark/cross symbol instead of text")
                break

    docs_root = root / "docs"
    for quadrant in SYMMETRIC_QUADRANTS:
        zh_dir = docs_root / "zh" / quadrant
        en_dir = docs_root / "en" / quadrant
        if not (zh_dir.is_dir() and en_dir.is_dir()):
            continue
        zh_files = {p.relative_to(zh_dir).as_posix() for p in zh_dir.rglob("*.md")}
        en_files = {p.relative_to(en_dir).as_posix() for p in en_dir.rglob("*.md")}
        for missing in sorted(zh_files - en_files):
            errors.append(f"docs/en/{quadrant}/{missing}: missing English mirror for zh/{quadrant}/{missing}")
        for extra in sorted(en_files - zh_files):
            errors.append(f"docs/zh/{quadrant}/{extra}: missing Chinese source for en/{quadrant}/{extra}")
    return errors


def _check_svg_assets(root: Path) -> list[str]:
    errors: list[str] = []
    docs_root = root / "docs"
    for lang in ("zh", "en"):
        images_dir = docs_root / lang / "images"
        if not images_dir.is_dir():
            continue
        for svg_path in sorted(images_dir.rglob("*.svg")):
            rel = svg_path.relative_to(root).as_posix()
            try:
                elem = ET.fromstring(svg_path.read_text(encoding="utf-8"))
            except ET.ParseError as exc:
                errors.append(f"{rel}: invalid SVG XML ({exc})")
                continue
            if not elem.tag.endswith("svg"):
                errors.append(f"{rel}: root tag must be <svg>, got {elem.tag!r}")

    zh_arch = docs_root / "zh" / "images" / "architecture"
    en_arch = docs_root / "en" / "images" / "architecture"
    if zh_arch.is_dir() and en_arch.is_dir():
        zh_svgs = {p.name for p in zh_arch.glob("*.svg")}
        en_svgs = {p.name for p in en_arch.glob("*.svg")}
        for missing in sorted(zh_svgs - en_svgs):
            errors.append(f"docs/en/images/architecture/{missing}: missing English SVG mirror")
        for extra in sorted(en_svgs - zh_svgs):
            errors.append(f"docs/zh/images/architecture/{extra}: missing Chinese SVG source")
    return errors


def check_docs(root: Path = ROOT) -> list[str]:
    """Run all developer documentation anti-drift checks and return error messages."""
    src_dir = str(root / "src")
    root_dir = str(root)
    for entry in (root_dir, src_dir):
        if entry not in sys.path:
            sys.path.append(entry)
    files = _iter_developer_docs(root)
    errors: list[str] = []
    errors.extend(_check_links(root, files))
    errors.extend(_check_legacy_syntax(root, files))
    errors.extend(_check_catalogs_and_support(root))
    errors.extend(_check_cli_coverage(root))
    errors.extend(_check_api_refs(root))
    errors.extend(_check_navigation_and_stubs(root))
    errors.extend(_check_style_rules(root, files))
    errors.extend(_check_svg_assets(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="Verify docs/ developer documentation against live code.")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if any drift is found.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root directory.")
    args = parser.parse_args(argv)
    errors = check_docs(args.root.resolve())
    if errors:
        for err in errors:
            LOGGER.error("[ERROR] %s", err)
        return 1 if args.check else 0
    LOGGER.info("OK: docs verification passed for %s", args.root.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
