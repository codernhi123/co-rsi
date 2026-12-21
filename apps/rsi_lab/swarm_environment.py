# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional SDK for the planner. No browser-supplied paths, packages or commands."""

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

VERSION = "0.2.9b1"
INSTALL_LOCK = threading.Lock()


def managed_python():
    folder = Path.home() / ".corsi" / "runtimes" / f"workswarm-{VERSION}"
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def compatible(python):
    if not python.is_absolute() or not python.is_file():
        return False
    script = Path(__file__).with_name("swarm_planner.py")
    check = "import runpy,sys; sys.exit(0 if runpy.run_path(sys.argv[1])['available']() else 1)"
    try:
        probe = subprocess.run(
            [str(python), "-I", "-B", "-c", check, str(script)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def install():
    """Provision one isolated, wheel-only SDK after explicit local confirmation."""
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("未找到 uv，请安装 uv 或使用已有 Python 环境。")
    if os.environ.get("CORSI_SWARM_PYTHON"):
        raise ValueError("已指定 CORSI_SWARM_PYTHON，请先检查该环境。")
    if not INSTALL_LOCK.acquire(blocking=False):
        raise ValueError("正在安装 JiuwenSwarm，请稍后重新检测。")
    try:
        python = managed_python()
        folder = python.parent.parent
        folder.parent.mkdir(parents=True, exist_ok=True)
        if folder.is_symlink() or folder.resolve() != folder or python.parent.is_symlink():
            raise ValueError("请检查本机受管环境目录。")
        commands = []
        if not python.is_file():
            commands.append(["venv", "--python", sys.executable, str(folder)])
        commands.append(
            [
                "pip",
                "install",
                "--python",
                str(python),
                "--only-binary",
                ":all:",
                f"workswarm=={VERSION}",
                "python-dotenv>=1,<2",
                "filelock>=3.30,<4",
                "PyYAML>=6,<7",
            ]
        )
        for args in commands:
            subprocess.run(
                [uv, "--no-config", *args],
                cwd=folder.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=600,
            )
        if not compatible(python):
            raise ValueError("SDK 安装完成但未通过规划协议检测，请检查兼容版本。")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("安装失败，请检查 uv、网络、Python 版本及可用磁盘空间后重试。") from None
    finally:
        INSTALL_LOCK.release()
