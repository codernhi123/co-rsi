# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WSL2 DrvFs filesystem guard, Windows deprecation, and workspace EOL checks."""

from pathlib import Path

import pytest

from corsi.application import doctor

pytestmark = pytest.mark.unit


def test_host_checks_fails_on_native_windows(monkeypatch):
    monkeypatch.setattr(doctor.sys, "platform", "win32")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)

    checks = doctor.host_checks()
    python_check = next(item for item in checks if item["id"] == "host.python")

    assert python_check["status"] == "fail"
    assert "WSL2" in python_check["reason"]
    assert "WSL2" in python_check["remediation"]


def test_wsl2_filesystem_check_fails_on_drvfs_mnt_c(monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.delenv("WSL_INTEROP", raising=False)

    result = doctor.wsl2_filesystem_check(
        paths=[Path("/mnt/c/Users/dev/co-rsi")],
        proc_version_path=Path("/nonexistent/proc/version"),
    )

    assert result["id"] == "wsl.filesystem"
    assert result["status"] == "fail"
    assert result["evidence"]["paths"] == ["/mnt/c/Users/dev/co-rsi"]
    assert "DrvFs" in result["reason"]


def test_wsl2_filesystem_check_passes_on_native_linux_path(monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.delenv("WSL_INTEROP", raising=False)

    result = doctor.wsl2_filesystem_check(
        paths=[Path("/home/user/co-rsi")],
        proc_version_path=Path("/nonexistent/proc/version"),
    )

    assert result["id"] == "wsl.filesystem"
    assert result["status"] == "pass"
    assert result["evidence"]["paths"] == [str(Path("/home/user/co-rsi").resolve())]


def test_wsl2_filesystem_check_defaults_to_cwd_and_catches_drive_root(monkeypatch):
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.setattr(doctor.Path, "cwd", lambda: Path("/mnt/d"))

    result = doctor.wsl2_filesystem_check(proc_version_path=Path("/nonexistent/proc/version"))

    assert result["id"] == "wsl.filesystem"
    assert result["status"] == "fail"
    assert result["evidence"]["paths"] == ["/mnt/d"]


def test_wsl2_filesystem_check_skips_when_not_wsl2(monkeypatch, tmp_path):
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    proc_version = tmp_path / "proc_version"
    proc_version.write_text("Linux version 6.8.0-generic", encoding="utf-8")

    result = doctor.wsl2_filesystem_check(
        paths=[Path("/mnt/c/Users/dev/co-rsi")],
        proc_version_path=proc_version,
    )

    assert result["id"] == "wsl.filesystem"
    assert result["status"] == "skip"
    assert result["required"] is False
    assert not doctor.failed([result])


def test_wsl2_detection_via_proc_version_and_non_drive_mnt_ignored(monkeypatch, tmp_path):
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    proc_version = tmp_path / "proc_version"
    proc_version.write_text("Linux version 5.15.153.1-microsoft-standard-WSL2", encoding="utf-8")

    assert doctor.is_wsl2(proc_version_path=proc_version) is True

    passed = doctor.wsl2_filesystem_check(
        paths=[Path("/mnt/wsl/shared")],
        proc_version_path=proc_version,
    )
    assert passed["status"] == "pass"


def test_workspace_eol_check_detects_crlf_and_passes_lf(tmp_path):
    gitattributes = tmp_path / ".gitattributes"
    gitattributes.write_text("*.sh text eol=lf\n*.py text eol=lf\n", encoding="utf-8")

    script = tmp_path / "examples" / "entrypoint.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"#!/bin/sh\r\necho hello\r\n")

    failed_result = doctor.workspace_eol_check(tmp_path)
    assert failed_result["id"] == "workspace.eol"
    assert failed_result["status"] == "fail"
    assert "examples/entrypoint.sh" in failed_result["evidence"]["crlf_files"]

    script.write_bytes(b"#!/bin/sh\necho hello\n")
    passed_result = doctor.workspace_eol_check(tmp_path)
    assert passed_result["id"] == "workspace.eol"
    assert passed_result["status"] == "pass"


def test_workspace_eol_check_requires_gitattributes_eol_lf(tmp_path):
    missing = doctor.workspace_eol_check(tmp_path)
    assert missing["status"] == "fail"

    (tmp_path / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")
    no_lf = doctor.workspace_eol_check(tmp_path)
    assert no_lf["status"] == "fail"


def test_repo_gitattributes_enforces_lf_for_core_extensions():
    repo_root = Path(__file__).resolve().parents[3]
    attrs = (repo_root / ".gitattributes").read_text(encoding="utf-8")

    expected_patterns = (
        "*.py text eol=lf",
        "*.sh text eol=lf",
        "*.yaml text eol=lf",
        "*.yml text eol=lf",
        "*.toml text eol=lf",
    )
    for pattern in expected_patterns:
        assert pattern in attrs
    assert "corsi/harness/codex/seed/** -text" in attrs

    result = doctor.workspace_eol_check(repo_root)
    assert result["status"] == "pass"
