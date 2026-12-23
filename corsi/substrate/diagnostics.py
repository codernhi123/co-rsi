# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Low-level host, filesystem, EOL, and preflight check primitives."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


class PreflightError(RuntimeError):
    def __init__(self, checks):
        self.checks = checks
        super().__init__("; ".join(f"{c['id']}: {c['reason']}" for c in checks if c["status"] in ("fail", "blocked")))


def check(
    identifier,
    status,
    reason,
    *,
    required=True,
    remediation="",
    blocked_by=(),
    evidence=None,
    kind="environment",
    mode="static",
):
    return dict(
        id=identifier,
        status=status,
        required=required,
        reason=reason,
        remediation=remediation,
        blocked_by=list(blocked_by),
        evidence=evidence or {},
        kind=kind,
        mode=mode,
    )


def failed(checks):
    return any(c["status"] == "fail" or (c["required"] and c["status"] == "blocked") for c in checks)


def nodes(value, path=""):
    if isinstance(value, dict):
        yield path, value
        for key, child in value.items():
            yield from nodes(child, f"{path}.{key}".strip("."))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from nodes(child, f"{path}.{index}")


_DRVFS_PATH_RE = re.compile(r"^/mnt/[A-Za-z](?:/|$)")
_EOL_SCAN_DIRS = ("corsi", "examples")
_EOL_SKIP_PARTS = frozenset({".git", "__pycache__", ".venv", "node_modules"})


def is_wsl2(env=None, proc_version_path=Path("/proc/version")):
    """Return True when running inside WSL2 based on env markers or /proc/version."""
    active_env = os.environ if env is None else env
    if active_env.get("WSL_DISTRO_NAME") or active_env.get("WSL_INTEROP"):
        return True
    if proc_version_path is None:
        return False
    try:
        if proc_version_path.is_file():
            return "microsoft" in proc_version_path.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False
    return False


def wsl2_filesystem_check(paths=None, *, env=None, proc_version_path=Path("/proc/version")):
    """Verify WSL2 workspaces reside on native Linux filesystem instead of Windows DrvFs (/mnt/<drive>)."""
    if not is_wsl2(env=env, proc_version_path=proc_version_path):
        return check(
            "wsl.filesystem",
            "skip",
            "Not running under WSL2",
            required=False,
        )
    if paths is None:
        targets = [Path.cwd()]
    elif isinstance(paths, (str, Path)):
        targets = [Path(paths)]
    else:
        targets = [Path(p) for p in paths]
    resolved_paths = [str(target.resolve()) for target in targets]
    offending_paths = [resolved for resolved in resolved_paths if _DRVFS_PATH_RE.match(resolved)]
    if offending_paths:
        return check(
            "wsl.filesystem",
            "fail",
            "Workspace resides on Windows DrvFs (/mnt/<drive>); move into native WSL2 Linux filesystem",
            remediation=(
                "Move repository and run directories under ~/ in the WSL2 ext4 filesystem "
                "for POSIX permissions and IO performance"
            ),
            evidence={"paths": offending_paths},
        )
    return check(
        "wsl.filesystem",
        "pass",
        "Workspace resides on native WSL2 Linux filesystem",
        evidence={"paths": resolved_paths},
    )


def _iter_eol_candidates(root: Path, sample_extensions: tuple[str, ...], max_per_dir: int = 500):
    top_count = 0
    try:
        top_entries = sorted(root.iterdir())
    except OSError:
        top_entries = []
    for entry in top_entries:
        if top_count >= max_per_dir:
            break
        if entry.is_file() and entry.suffix in sample_extensions:
            top_count += 1
            yield entry
    codex_seed = root / "corsi" / "harness" / "codex" / "seed"
    for subdir in _EOL_SCAN_DIRS:
        base = root / subdir
        if not base.is_dir():
            continue
        dir_count = 0
        for current_root, dirs, files in os.walk(base):
            current_path = Path(current_root)
            dirs[:] = sorted(
                d for d in dirs if d not in _EOL_SKIP_PARTS and (current_path / d) != codex_seed
            )
            for name in sorted(files):
                if dir_count >= max_per_dir:
                    break
                candidate = current_path / name
                if candidate.suffix in sample_extensions:
                    dir_count += 1
                    yield candidate
            if dir_count >= max_per_dir:
                break


def workspace_eol_check(root: Path, *, sample_extensions=(".sh", ".py")) -> dict:
    """Check that root/.gitattributes enforces eol=lf and scanned files use LF line endings."""
    root_path = Path(root)
    gitattributes = root_path / ".gitattributes"
    if not gitattributes.is_file():
        return check(
            "workspace.eol",
            "fail",
            "Missing .gitattributes with eol=lf rules",
            remediation="Add .gitattributes with explicit text eol=lf rules and renormalize checkout",
            evidence={"gitattributes": str(gitattributes)},
        )
    try:
        attrs_text = gitattributes.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return check(
            "workspace.eol",
            "fail",
            f"Unable to read .gitattributes ({type(exc).__name__})",
            remediation="Ensure .gitattributes is readable and specifies text eol=lf",
            evidence={"gitattributes": str(gitattributes)},
        )
    if "eol=lf" not in attrs_text:
        return check(
            "workspace.eol",
            "fail",
            ".gitattributes does not enforce eol=lf",
            remediation="Add explicit text eol=lf rules to .gitattributes and renormalize checkout",
            evidence={"gitattributes": str(gitattributes)},
        )
    crlf_files = []
    checked_count = 0
    for candidate in _iter_eol_candidates(root_path, tuple(sample_extensions)):
        checked_count += 1
        try:
            if b"\r\n" in candidate.read_bytes():
                crlf_files.append(str(candidate.relative_to(root_path)))
                if len(crlf_files) >= 20:
                    break
        except OSError:
            continue
    if crlf_files:
        return check(
            "workspace.eol",
            "fail",
            "CRLF line endings detected in workspace files",
            remediation="Convert CRLF files to LF (e.g. git add --renormalize . or dos2unix)",
            evidence={"crlf_files": crlf_files, "checked_files": checked_count},
        )
    return check(
        "workspace.eol",
        "pass",
        "Workspace .gitattributes enforces eol=lf and scanned files use LF",
        evidence={"checked_files": checked_count},
    )


def host_checks():
    if sys.platform == "win32":
        python_check = check(
            "host.python",
            "fail",
            "Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker.",
            remediation=(
                "Install WSL2 (Ubuntu) with Docker Desktop WSL2 backend and move your "
                "workspace into the Linux filesystem (~/)"
            ),
        )
    else:
        supported_host = sys.platform in ("linux", "darwin") and (3, 11) <= sys.version_info[:2] < (3, 14)
        python_check = check(
            "host.python",
            "pass" if supported_host else "fail",
            "Requires Linux or macOS and Python >=3.11,<3.14",
            remediation="Use a supported interpreter or Linux container",
        )
    results = [python_check]
    if sys.platform == "win32":
        results.append(
            check(
                "process.scope",
                "fail",
                "Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker.",
                remediation="Run CO-RSI inside WSL2 + Docker for POSIX process supervision",
            )
        )
    else:
        try:
            from corsi.substrate.process.process_scope import ProcessProbe

            backend = ProcessProbe().backend
            results.append(
                check(
                    "process.scope",
                    "pass",
                    "Observation backend available; active self-check is separate",
                    evidence=dict(backend=backend),
                )
            )
        except Exception as exc:
            results.append(
                check(
                    "process.scope",
                    "fail",
                    f"Observation backend unavailable ({type(exc).__name__})",
                    remediation="Restore process observation permissions",
                )
            )
    results.append(wsl2_filesystem_check())
    return results
