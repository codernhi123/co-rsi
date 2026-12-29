# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify release documentation link integrity, bilingual parity, CLI alignment, and third-party notices."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
BILINGUAL_SECTIONS = {
    "tutorial": (
        "01-first-evolution.md",
        "02-first-extension.md",
        "03-workspace-quickstart.md",
    ),
    "explanation": (
        "architecture.md",
        "recipe-and-targets.md",
        "evaluation-and-comparison.md",
        "execution-and-recovery.md",
        "sandbox-architecture.md",
        "storage-and-workspace.md",
    ),
    "how-to": (
        "develop-corsi.md",
        "setup/install.md",
        "setup/prepare-dataset.md",
        "setup/run-in-browser.md",
        "configure/judge.md",
        "configure/liteagent.md",
        "configure/model-rsi.md",
        "configure/sandbox.md",
        "configure/scheduling-and-budget.md",
        "configure/search-strategies.md",
        "operations/branch-from-checkpoint.md",
        "operations/evaluate-candidates.md",
        "operations/hotfix-config.md",
        "operations/manage-runs.md",
        "operations/monitor-with-meta-agent.md",
        "operations/run-experiment.md",
        "operations/transfer-candidates.md",
    ),
    "reference": (
        "README.md",
        "cli.md",
        "experiment-config.md",
        "model-pricing.md",
        "operator-catalog.md",
        "orchestrator-catalog.md",
        "run-reports.md",
        "support-matrix.md",
        "supported-components.md",
        "api/adapters-and-harnesses.md",
        "api/experiment-checkpoint-hotfix.md",
        "api/operators-and-runtime.md",
        "api/sandbox-and-isolation.md",
    ),
}
CLI_DOCUMENTED_COMMANDS = (
    "doctor",
    "init",
    "plan",
    "prepare",
    "evaluate",
    "run",
    "report",
    "example",
    "harness",
    "checkpoint",
    "agent",
    "hotfix",
    "meta-agent",
)


def _checked_markdown_files() -> list[Path]:
    files = [
        PROJECT / "README.md",
        PROJECT / "README.zh.md",
        PROJECT / "CHANGELOG.md",
        PROJECT / "docs" / "README.md",
        PROJECT / "docs" / "README.zh.md",
    ]
    for lang in ("zh", "en"):
        for section, names in BILINGUAL_SECTIONS.items():
            for name in names:
                files.append(PROJECT / "docs" / lang / section / name)
    return files


def _strip_code_blocks(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.DOTALL)


def test_bilingual_four_column_parity() -> None:
    for section, names in BILINGUAL_SECTIONS.items():
        for name in names:
            zh_doc = PROJECT / "docs" / "zh" / section / name
            en_doc = PROJECT / "docs" / "en" / section / name
            assert zh_doc.is_file(), f"Missing Chinese doc: {zh_doc}"
            assert en_doc.is_file(), f"Missing English doc: {en_doc}"


def test_release_markdown_links_resolve() -> None:
    broken: list[str] = []
    for doc in _checked_markdown_files():
        assert doc.is_file(), f"Missing doc file: {doc}"
        cleaned = _strip_code_blocks(doc.read_text(encoding="utf-8"))
        for target in LINK_RE.findall(cleaned):
            href = target.split()[0].strip()
            if href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel = href.split("#", 1)[0]
            if not rel:
                continue
            resolved = (doc.parent / rel).resolve()
            if not resolved.exists():
                broken.append(f"{doc.relative_to(PROJECT)} -> {href}")
    assert not broken, "Broken markdown links:\n" + "\n".join(broken)


def test_third_party_notice_clean_and_synced() -> None:
    import tomllib

    root_notice = PROJECT / "Third_Party_Open_Source_Software_Notice.txt"
    runtime_notice = (
        PROJECT / "corsi" / "substrate" / "container" / "runtime" / "Third_Party_Open_Source_Software_Notice.txt"
    )
    root_text = root_notice.read_text(encoding="utf-8")
    assert "src/corsi/" not in root_text
    assert not runtime_notice.exists()
    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = (
        pyproject.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
        .get("force-include", {})
    )
    assert "Third_Party_Open_Source_Software_Notice.txt" not in force_include


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_cli_reference_matches_live_parser(lang: str) -> None:
    cli_mod = importlib.import_module("corsi.cli.main")
    parser = cli_mod._parser()
    subparsers_action = next(
        action for action in parser._actions if getattr(action, "choices", None) is not None
    )
    live_commands = set(subparsers_action.choices)
    cli_doc = (PROJECT / "docs" / lang / "reference" / "cli.md").read_text(encoding="utf-8")
    missing_from_doc = [cmd for cmd in CLI_DOCUMENTED_COMMANDS if f"`corsi {cmd}`" not in cli_doc]
    missing_from_parser = [cmd for cmd in CLI_DOCUMENTED_COMMANDS if cmd not in live_commands]
    assert not missing_from_doc, f"Missing in {lang}/reference/cli.md: {missing_from_doc}"
    assert not missing_from_parser, f"Missing from live CLI parser: {missing_from_parser}"


def test_algorithm_and_example_counts_match_live_code() -> None:
    from corsi.application.catalog.catalog import list_examples

    ga_algos = {"gepa", "ace", "ahe", "opro", "rrsi", "skillopt"}
    algo_dir = PROJECT / "corsi" / "algorithm"
    actual_algos = sorted(p.name for p in algo_dir.iterdir() if p.is_dir() and not p.name.startswith("__"))
    exp_algos = [name for name in actual_algos if name not in ga_algos]
    exp_count = len(exp_algos)
    fetch_count = len(list_examples(distribution="fetch"))

    readme_en = (PROJECT / "README.md").read_text(encoding="utf-8")
    readme_zh = (PROJECT / "README.zh.md").read_text(encoding="utf-8")
    changelog = (PROJECT / "CHANGELOG.md").read_text(encoding="utf-8")
    matrix_zh = (PROJECT / "docs" / "zh" / "reference" / "support-matrix.md").read_text(encoding="utf-8")
    matrix_en = (PROJECT / "docs" / "en" / "reference" / "support-matrix.md").read_text(encoding="utf-8")

    assert f"plus {exp_count} Experimental algorithms" in readme_en
    assert f"保留 {exp_count} 个 Experimental 算法" in readme_zh
    assert f"{fetch_count} official fetchable examples" in changelog
    assert f"全量 {fetch_count} 个官方案例" in matrix_zh
    assert f"All {fetch_count} official examples" in matrix_en


@pytest.mark.parametrize(
    ("label", "rel_path"),
    [
        ("CHANGELOG.md", "CHANGELOG.md"),
        ("zh/support-matrix.md", "docs/zh/reference/support-matrix.md"),
        ("en/support-matrix.md", "docs/en/reference/support-matrix.md"),
    ],
)
def test_experimental_algorithms_listed_in_release_docs(label: str, rel_path: str) -> None:
    ga_algos = {"gepa", "ace", "ahe", "opro", "rrsi", "skillopt"}
    algo_dir = PROJECT / "corsi" / "algorithm"
    actual_algos = sorted(p.name for p in algo_dir.iterdir() if p.is_dir() and not p.name.startswith("__"))
    exp_algos = [name for name in actual_algos if name not in ga_algos]
    text = (PROJECT / rel_path).read_text(encoding="utf-8")
    missing = [name for name in exp_algos if f"`{name}`" not in text]
    assert not missing, f"{label} missing Experimental algorithms: {missing}"
