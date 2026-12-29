# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host toolchain preflight and os_light sandbox wrapping for Harness source builds."""

from __future__ import annotations

import os
import platform as _platform
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from corsi.substrate.sandbox.backends.seatbelt_darwin import sbpl_escape

_SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"
_MAJOR_VERSION_RE = re.compile(r"(\d+)\.\d+")
_LINUX_SYSTEM_READ_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/lib32",
    "/etc",
    "/opt",
)
_MACOS_SYSTEM_READ_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/private/etc",
    "/private/var/db",
    "/opt/homebrew",
    "/usr/local",
)


def host_platform() -> tuple[str, str, str]:
    """Return ``(os_name, arch_norm, f"{os_name}/{arch_norm}")`` for supported build hosts."""
    if sys.platform.startswith("linux"):
        os_name = "linux"
    elif sys.platform == "darwin":
        os_name = "darwin"
    else:
        raise ValueError(
            f"Unsupported host platform {sys.platform!r} for Harness source builds; "
            "use Linux or macOS (WSL2 on Windows)"
        )
    raw_arch = _platform.machine().strip().lower()
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    arch_norm = arch_map.get(raw_arch)
    if arch_norm is None:
        raise ValueError(f"Unsupported host architecture {raw_arch!r} for Harness source builds")
    return os_name, arch_norm, f"{os_name}/{arch_norm}"


def check_os_light_available() -> str:
    """Verify the host OS-light sandbox binary (bwrap on Linux, sandbox-exec on macOS) exists."""
    os_name, _, _ = host_platform()
    if os_name == "linux":
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise ValueError(
                "Offline Harness source builds require bubblewrap (`bwrap`) on Linux; "
                "install it (e.g. `apt install bubblewrap`) and retry"
            )
        return str(Path(bwrap).resolve())
    if not Path(_SANDBOX_EXEC_BIN).is_file():
        raise ValueError(
            f"Offline Harness source builds require macOS Seatbelt ({_SANDBOX_EXEC_BIN})"
        )
    return _SANDBOX_EXEC_BIN


def require_host_tool(
    name: str,
    *,
    version_args: Sequence[str] = ("--version",),
    install_hint: str = "",
) -> tuple[str, str]:
    """Locate a host build executable and return ``(absolute_path, first_version_line)``."""
    binary = shutil.which(name)
    hint = f" ({install_hint})" if install_hint else ""
    if not binary:
        raise ValueError(f"Required host build tool {name!r} is missing from PATH{hint}")
    try:
        completed = subprocess.run(
            [binary, *version_args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Failed executing {name!r} ({binary}): {exc}{hint}") from exc
    output = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0:
        raise ValueError(f"Host build tool {name!r} failed version check: {output}{hint}")
    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
    # Preserve argv[0] basename for multicall symlink shims (e.g. rustup -> cargo/rustc, volta, mise).
    return os.path.abspath(binary), first_line


def parse_major_version(version_line: str) -> int | None:
    """Extract the leading semver major version integer from a CLI version string."""
    match = _MAJOR_VERSION_RE.search(version_line or "")
    if match is None:
        return None
    return int(match.group(1))


def _unique_existing_realpaths(paths: Sequence[str | Path]) -> list[str]:
    result: list[str] = []
    for raw in paths:
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.exists():
            continue
        real = os.path.realpath(str(candidate))
        if real not in result:
            result.append(real)
    return result


def _render_build_sbpl(
    writable_dirs: Sequence[str | Path],
    extra_read_paths: Sequence[str | Path],
) -> str:
    home = Path.home()
    read_candidates: list[str | Path] = [
        *_MACOS_SYSTEM_READ_PATHS,
        home / ".rustup",
        home / ".cargo",
        os.environ.get("RUSTUP_HOME", ""),
        os.environ.get("CARGO_HOME", ""),
        *extra_read_paths,
    ]
    read_paths = _unique_existing_realpaths(read_candidates)
    rw_paths = [os.path.realpath(str(path)) for path in writable_dirs]
    lines: list[str] = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow signal (target self))",
        "(allow file-read-metadata)",
        '(allow file-read* (literal "/"))',
        '(allow file-read* file-write* (literal "/dev/null") (literal "/dev/tty"))',
        '(allow file-read* (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/zero"))',
    ]
    if read_paths:
        clauses = " ".join(f'(subpath "{sbpl_escape(path)}")' for path in read_paths)
        lines.append(f"(allow file-read* {clauses})")
    for path in rw_paths:
        lines.append(f'(allow file-read* file-write* (subpath "{sbpl_escape(path)}"))')
    lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def _is_under_any(path: str, prefixes: Sequence[str]) -> bool:
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def build_isolated_argv(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    writable_dirs: Sequence[str | Path],
    extra_read_paths: Sequence[str | Path] = (),
    online: bool = False,
) -> list[str]:
    """Wrap a build command in an offline os_light sandbox without creating temporary profile files."""
    if not argv:
        raise ValueError("Build command argv must not be empty")
    if online:
        return list(argv)
    os_name, _, _ = host_platform()
    sandbox_bin = check_os_light_available()
    resolved_cwd = str(Path(cwd).resolve())
    if os_name == "linux":
        home = Path.home()
        user_read_candidates: list[str | Path] = [
            home / ".rustup",
            home / ".cargo",
            os.environ.get("RUSTUP_HOME", ""),
            os.environ.get("CARGO_HOME", ""),
            *extra_read_paths,
        ]
        cmd: list[str] = [sandbox_bin]
        for sys_path in _LINUX_SYSTEM_READ_PATHS:
            cmd.extend(["--ro-bind-try", sys_path, sys_path])
        # Mount /tmp before user/extra read-only binds so paths under /tmp remain visible.
        cmd.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])
        for real_path in _unique_existing_realpaths(user_read_candidates):
            if _is_under_any(real_path, _LINUX_SYSTEM_READ_PATHS):
                continue
            cmd.extend(["--ro-bind", real_path, real_path])
        for raw in writable_dirs:
            resolved = str(Path(raw).resolve())
            cmd.extend(["--bind", resolved, resolved])
        cmd.extend(
            [
                "--unshare-user",
                "--unshare-pid",
                "--unshare-net",
                "--die-with-parent",
                "--new-session",
                "--chdir",
                resolved_cwd,
                "--",
                *argv,
            ]
        )
        return cmd

    profile_text = _render_build_sbpl(writable_dirs, extra_read_paths)
    return [sandbox_bin, "-p", profile_text, *argv]
