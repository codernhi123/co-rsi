# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for scripts/verify_docs.py anti-drift checks."""

from pathlib import Path

from scripts.verify_docs import (
    _check_api_refs,
    _check_catalogs_and_support,
    _check_cli_coverage,
    _check_cli_examples,
    _check_legacy_syntax,
    _check_links,
    _check_navigation_and_stubs,
    _check_style_rules,
    _check_svg_assets,
    check_docs,
)
from tests.support.paths import PROJECT


def test_repo_docs_pass_verification() -> None:
    assert check_docs(PROJECT) == []


def test_detects_broken_link(tmp_path: Path) -> None:
    doc = tmp_path / "docs" / "zh" / "guide.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("[missing](../nope.md)\n", encoding="utf-8")
    errors = _check_links(tmp_path, [doc])
    assert len(errors) == 1
    assert "broken link" in errors[0]


def test_detects_legacy_syntax(tmp_path: Path) -> None:
    doc = tmp_path / "docs" / "zh" / "how-to" / "configure" / "old.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "Use `agent.target.max_turns`.\n\n```yaml\nbenchmark:\n  name: x\n```\n",
        encoding="utf-8",
    )
    errors = _check_legacy_syntax(tmp_path, [doc])
    assert any("agent.target." in err for err in errors)
    assert any("benchmark:" in err for err in errors)


def test_detects_unlinked_doc_and_en_stub(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    (docs / "zh" / "how-to" / "operations").mkdir(parents=True)
    (docs / "en" / "explanation").mkdir(parents=True)
    (docs / "README.zh.md").write_text("# Docs\n", encoding="utf-8")
    (docs / "README.md").write_text("# Docs\n", encoding="utf-8")
    (docs / "zh" / "how-to" / "operations" / "manage-orphan.md").write_text("# Orphan\n", encoding="utf-8")
    (docs / "en" / "explanation" / "stub.md").write_text("# Stub\n\nToo short.\n", encoding="utf-8")

    errors = _check_navigation_and_stubs(tmp_path)
    assert any("how-to/operations/manage-orphan.md" in err for err in errors)
    assert any("stub.md" in err and "stub page" in err for err in errors)


def test_detects_truncated_en_mirror(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    (docs / "zh" / "how-to" / "setup").mkdir(parents=True)
    (docs / "en" / "how-to" / "setup").mkdir(parents=True)
    (docs / "README.zh.md").write_text("- [Install](zh/how-to/setup/install.md)\n", encoding="utf-8")
    (docs / "README.md").write_text("- [Install](en/how-to/setup/install.md)\n", encoding="utf-8")
    zh_body = "# Install\n\n" + "\n".join(f"Line {i}." for i in range(55))
    en_body = "# Install\n\n" + "\n".join(f"Line {i}." for i in range(18))
    (docs / "zh" / "how-to" / "setup" / "install.md").write_text(zh_body, encoding="utf-8")
    (docs / "en" / "how-to" / "setup" / "install.md").write_text(en_body, encoding="utf-8")

    errors = _check_navigation_and_stubs(tmp_path)
    assert any("severely truncated relative to zh" in err for err in errors)


def test_detects_missing_catalog_entries(tmp_path: Path) -> None:
    ref_dir = tmp_path / "docs" / "zh" / "reference"
    ref_dir.mkdir(parents=True)
    for name in ("operator-catalog.md", "orchestrator-catalog.md", "supported-components.md"):
        (ref_dir / name).write_text("# Empty\n", encoding="utf-8")

    errors = _check_catalogs_and_support(tmp_path)
    assert any("missing operators" in err for err in errors)
    assert any("missing orchestrators" in err for err in errors)
    assert any("missing benchmark" in err for err in errors)


def test_detects_missing_api_symbol_and_param_mismatch(tmp_path: Path) -> None:
    src_file = tmp_path / "corsi" / "application" / "hotfix.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("# placeholder\n", encoding="utf-8")
    api_doc = tmp_path / "docs" / "zh" / "reference" / "api" / "sample.md"
    api_doc.parent.mkdir(parents=True)
    api_doc.write_text(
        "# Sample\n\n## [corsi/application/hotfix.py](../../../../corsi/application/hotfix.py)\n\n"
        "### NoSuchSymbol\n\n"
        "### inspect\n\n```python\ndef inspect(wrong_arg)\n```\n\n"
        "最小示例：\n\n```python\nfrom corsi.application import hotfix\n```\n",
        encoding="utf-8",
    )

    errors = _check_api_refs(tmp_path)
    assert any("symbol NoSuchSymbol missing from corsi.application.hotfix" in err for err in errors)
    assert any("inspect params doc=['wrong_arg']" in err for err in errors)


def test_api_refs_ignore_example_blocks(tmp_path: Path) -> None:
    src_file = tmp_path / "corsi" / "application" / "hotfix.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("# placeholder\n", encoding="utf-8")
    api_doc = tmp_path / "docs" / "zh" / "reference" / "api" / "sample.md"
    api_doc.parent.mkdir(parents=True)
    api_doc.write_text(
        "# Sample\n\n## [corsi/application/hotfix.py](../../../../corsi/application/hotfix.py)\n\n"
        "### inspect\n\n最小示例：\n\n```python\nfrom corsi.application import hotfix\nhotfix.inspect('runs/x')\n```\n",
        encoding="utf-8",
    )

    assert _check_api_refs(tmp_path) == []


def test_style_rules_headings_and_fences(tmp_path: Path) -> None:
    doc = tmp_path / "docs" / "zh" / "how-to" / "configure" / "sample.md"
    doc.parent.mkdir(parents=True)
    many = "\n\n".join(f"## H{i}\n\ntext" for i in range(25))
    doc.write_text(f"# Title\n\n```python\n#### not a heading\n```\n\n#### Too Deep\n\n{many}\n", encoding="utf-8")

    errors = _check_style_rules(tmp_path, [doc])
    assert any("Too Deep" in err for err in errors)
    assert not any("not a heading" in err for err in errors)
    assert not any("exceeds limit" in err for err in errors)


def test_style_rules_naming_checkmarks_and_symmetry(tmp_path: Path) -> None:
    zh_tut = tmp_path / "docs" / "zh" / "tutorial" / "intro.md"
    zh_how_flat = tmp_path / "docs" / "zh" / "how-to" / "01-BadName.md"
    zh_how_misc = tmp_path / "docs" / "zh" / "how-to" / "misc" / "run-x.md"
    zh_how_numdir = tmp_path / "docs" / "zh" / "how-to" / "01-setup" / "install.md"
    zh_how_stutter = tmp_path / "docs" / "zh" / "how-to" / "configure" / "configure-sandbox.md"
    zh_how_ok = tmp_path / "docs" / "zh" / "how-to" / "configure" / "sandbox.md"
    zh_how_root = tmp_path / "docs" / "zh" / "how-to" / "develop-corsi.md"
    zh_how_ext = tmp_path / "docs" / "zh" / "how-to" / "extending" / "develop-corsi.md"
    zh_how_noun = tmp_path / "docs" / "zh" / "how-to" / "operations" / "games.md"
    zh_exp = tmp_path / "docs" / "zh" / "explanation" / "topic.md"
    en_how = tmp_path / "docs" / "en" / "how-to" / "configure"
    en_exp = tmp_path / "docs" / "en" / "explanation"
    for p in (
        zh_tut,
        zh_how_flat,
        zh_how_misc,
        zh_how_numdir,
        zh_how_stutter,
        zh_how_ok,
        zh_how_root,
        zh_how_ext,
        zh_how_noun,
        zh_exp,
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
    en_how.mkdir(parents=True, exist_ok=True)
    en_exp.mkdir(parents=True, exist_ok=True)

    zh_tut.write_text("# Intro\n", encoding="utf-8")
    zh_how_flat.write_text("# Bad\n\n| A | B |\n| --- | --- |\n| x | ✓ |\n", encoding="utf-8")
    zh_how_misc.write_text("# Misc\n", encoding="utf-8")
    zh_how_numdir.write_text("# NumDir\n", encoding="utf-8")
    zh_how_stutter.write_text("# Stutter\n", encoding="utf-8")
    zh_how_ok.write_text("# Sandbox\n", encoding="utf-8")
    (en_how / "sandbox.md").write_text("# Sandbox\n", encoding="utf-8")
    zh_how_root.write_text("# Develop\n", encoding="utf-8")
    (tmp_path / "docs" / "en" / "how-to" / "develop-corsi.md").write_text("# Develop\n", encoding="utf-8")
    zh_how_ext.write_text("# Ext\n", encoding="utf-8")
    zh_how_noun.write_text("# Games\n", encoding="utf-8")
    zh_exp.write_text("# Topic\n", encoding="utf-8")

    files = [
        zh_tut,
        zh_how_flat,
        zh_how_misc,
        zh_how_numdir,
        zh_how_stutter,
        zh_how_ok,
        zh_how_root,
        zh_how_ext,
        zh_how_noun,
        zh_exp,
    ]
    errors = _check_style_rules(tmp_path, files)
    assert any("tutorial filename must start with NN-" in err for err in errors)
    assert any("filename must be kebab-case" in err for err in errors)
    assert any("must not use numeric prefix" in err for err in errors)
    assert any("must live under exactly one domain subdirectory" in err for err in errors)
    assert any("invalid how-to domain subdirectory 'misc'" in err for err in errors)
    assert any("invalid how-to domain subdirectory 'extending'" in err for err in errors)
    assert any("non-tutorial directory must not use numeric prefix ('01-setup')" in err for err in errors)
    assert any("must not repeat 'configure-' prefix" in err for err in errors)
    assert not any("configure/sandbox.md" in err for err in errors)
    assert not any("zh/how-to/develop-corsi.md" in err for err in errors)
    assert any("must start with an approved action verb ('games')" in err for err in errors)
    assert any("missing English mirror for zh/how-to/operations/games.md" in err for err in errors)
    assert any("checkmark/cross symbol" in err for err in errors)
    assert any("missing English mirror for zh/explanation/topic.md" in err for err in errors)


def test_svg_assets_validate_xml_and_symmetry(tmp_path: Path) -> None:
    zh_dir = tmp_path / "docs" / "zh" / "images" / "architecture"
    en_dir = tmp_path / "docs" / "en" / "images" / "architecture"
    zh_dir.mkdir(parents=True)
    en_dir.mkdir(parents=True)
    (zh_dir / "diagram.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
    (en_dir / "broken.svg").write_text("<svg><unclosed></svg>", encoding="utf-8")

    errors = _check_svg_assets(tmp_path)
    assert any("broken.svg" in err and "invalid SVG XML" in err for err in errors)
    assert any("diagram.svg" in err and "missing English SVG mirror" in err for err in errors)
    assert any("broken.svg" in err and "missing Chinese SVG source" in err for err in errors)


def test_cli_examples_catch_invalid_flags_and_ignore_inline(tmp_path: Path) -> None:
    doc = tmp_path / "docs" / "zh" / "guide.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "Use `corsi run --resume` to continue.\n"
        "Counter-example inline: `corsi run --run-dir runs/x`.\n\n"
        "```sh\n"
        "corsi example fetch --target framework\n"
        "corsi run --output runs/x --bad-flag 1\n"
        "```\n",
        encoding="utf-8",
    )
    errors = _check_cli_examples(tmp_path)
    assert any("unrecognized arguments: --target" in err for err in errors)
    assert any("unrecognized arguments: --bad-flag" in err for err in errors)
    assert not any("--resume" in err for err in errors)
    assert not any("--run-dir" in err for err in errors)


def test_cli_coverage_catches_invalid_table_flag_and_backend(tmp_path: Path) -> None:
    cli_doc = tmp_path / "docs" / "zh" / "reference" / "cli.md"
    cli_doc.parent.mkdir(parents=True)
    cli_doc.write_text(
        "| `corsi evaluate` | eval | `--output`, `--recipe` |\n"
        "- `corsi agent check [--backend NAME]`: `alfworld`, `liteagent`\n",
        encoding="utf-8",
    )
    errors = _check_cli_coverage(tmp_path)
    assert any("`corsi evaluate` documents unknown flag `--recipe`" in err for err in errors)
    assert any("`corsi agent check` documents invalid backend(s) ['alfworld']" in err for err in errors)
