# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contract tests for single version source, PEP 508 checks, and dual-mode dependencies."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
import tomllib

from corsi import __version__, get_version
from corsi.cli import main as cli_main
from corsi.harness import environment
from scripts.dependency_mode import audit_dependencies
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def test_single_version_source_and_cli_version_flag(capsys):
    assert get_version() == __version__
    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["hatch"]["version"]["path"] == "corsi/__init__.py"

    code = cli_main(["--version"])
    assert code == 0
    out = capsys.readouterr().out.strip()
    assert out == f"corsi {__version__}"


def test_harness_environment_accepts_compatible_range_and_rejects_mismatch(monkeypatch, tmp_path):
    project_toml = tmp_path / "pyproject.toml"
    project_toml.write_text(
        '[project]\nname = "corsi"\nrequires-python = ">=3.11,<3.14"\n'
        'dependencies = ["openjiuwen>=0.1.20.post1,<0.2"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(environment, "asset", lambda name: project_toml if name == "framework-project" else None)

    monkeypatch.setattr(environment.importlib.metadata, "version", lambda _: "0.1.20.post1")
    ok_result = environment.check("jiuwenswarm")
    assert ok_result["framework_openjiuwen"] == {"expected": "<0.2,>=0.1.20.post1", "installed": "0.1.20.post1"}
    assert "Framework openjiuwen differs from the project declaration" not in ok_result["issues"]

    monkeypatch.setattr(environment.importlib.metadata, "version", lambda _: "0.2.0")
    bad_result = environment.check("jiuwenswarm")
    assert "Framework openjiuwen differs from the project declaration" in bad_result["issues"]
    lite_result = environment.check("liteagent")
    assert "Framework openjiuwen differs from the project declaration" not in lite_result["issues"]


_REPO_ASSETS = ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "Third_Party_Open_Source_Software_Notice.txt")


def _copy_repo_with_mode(tmp_path: Path, *, mode: str, version: str) -> Path:
    fake_repo = tmp_path / "repo"
    (fake_repo / "corsi").mkdir(parents=True, exist_ok=True)
    for asset in _REPO_ASSETS:
        shutil.copy2(PROJECT / asset, fake_repo / asset)
    pyproject_path = fake_repo / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    updated = re.sub(r'mode = "(?:develop|release)"', f'mode = "{mode}"', pyproject_text, count=1)
    pyproject_path.write_text(updated, encoding="utf-8")
    (fake_repo / "corsi" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    return fake_repo


def test_dependency_mode_audit_passes_for_repo_and_blocks_dev_in_release(tmp_path):
    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    declared_mode = pyproject["tool"]["corsi"]["dependencies"]["mode"]
    repo_report = audit_dependencies(PROJECT)
    assert repo_report["ok"] is True, repo_report["issues"]
    assert repo_report["mode"] == declared_mode
    assert repo_report["version"] == __version__

    # Release mode must block `.dev` version suffix or VCS URL dependencies.
    fake_repo = _copy_repo_with_mode(tmp_path, mode="develop", version="0.1.0.dev0")
    release_report = audit_dependencies(fake_repo, mode="release")
    assert release_report["ok"] is False
    assert any(".dev" in issue for issue in release_report["issues"])


def test_dependency_mode_rejects_declared_develop_in_release_mode(tmp_path):
    fake_repo = _copy_repo_with_mode(tmp_path, mode="develop", version="0.1.0")

    mismatch = audit_dependencies(fake_repo, mode="release")
    assert mismatch["ok"] is False
    assert any("mode is 'develop', expected 'release'" in issue for issue in mismatch["issues"])

    pyproject_path = fake_repo / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    pyproject_path.write_text(pyproject_text.replace('mode = "develop"', 'mode = "release"', 1), encoding="utf-8")

    ok_report = audit_dependencies(fake_repo, mode="release")
    assert ok_report["ok"] is True, ok_report["issues"]
    assert ok_report["declared_mode"] == "release"
    assert ok_report["mode"] == "release"


def test_dependency_mode_rejects_release_version_in_develop_mode(tmp_path):
    fake_repo = _copy_repo_with_mode(tmp_path, mode="develop", version="0.1.0")

    default_report = audit_dependencies(fake_repo)
    assert default_report["ok"] is False
    assert any(".dev" in issue for issue in default_report["issues"])

    explicit_report = audit_dependencies(fake_repo, mode="develop")
    assert explicit_report["ok"] is False
    assert any(".dev" in issue for issue in explicit_report["issues"])
