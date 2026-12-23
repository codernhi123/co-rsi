# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pluggable prepare-phase Harbor environment image resolution and Dockerfile freezing."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class EnvironmentImageResolver(Protocol):
    """Resolve and freeze a Harbor task's environment image identifier during prepare()."""

    def resolve_image(self, task_dir: Path, declared_image: str | None, *, task_id: str) -> str | None:
        """Return an immutable image reference for task_dir, or None when image is deferred."""


def _directory_digest(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


CommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


def _default_command_runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


class DockerCliImageBuilder:
    """Prepare-time Dockerfile builder freezing environment/Dockerfile into an immutable image ID."""

    def __init__(
        self,
        *,
        docker_bin: str | None = None,
        command_runner: CommandRunner | None = None,
        tag_prefix: str = "corsi-harbor",
    ) -> None:
        self._docker_bin = docker_bin
        self._runner = command_runner or _default_command_runner
        self._tag_prefix = tag_prefix

    def _resolve_docker_bin(self) -> str:
        resolved = self._docker_bin or shutil.which("docker")
        if not resolved:
            raise ValueError("Docker CLI is required to prebuild Harbor environment/Dockerfile during prepare()")
        return resolved

    def resolve_image(self, task_dir: Path, declared_image: str | None, *, task_id: str) -> str | None:
        """Return declared_image directly, or build & freeze environment/Dockerfile at prepare time."""
        del task_id
        if declared_image and declared_image.strip():
            return declared_image.strip()
        env_dir = task_dir / "environment"
        dockerfile = env_dir / "Dockerfile"
        if not dockerfile.is_file():
            return None
        docker_bin = self._resolve_docker_bin()
        digest_hex = _directory_digest(env_dir)
        tag = f"{self._tag_prefix}-{digest_hex[:16]}:frozen"
        proc = self._runner(
            [docker_bin, "build", "-q", "-t", tag, "-f", str(dockerfile), str(env_dir)],
            env_dir,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise ValueError(f"Failed to build Harbor Dockerfile in {env_dir}: {detail}")
        image_id = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
        return image_id or tag
