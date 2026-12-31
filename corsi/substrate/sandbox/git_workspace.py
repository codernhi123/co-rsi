# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Export a Git patch from an isolated Git checkout."""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from corsi.substrate.process.environment import environment_value
from corsi.substrate.sandbox.artifacts import artifact_mounts, unpack_artifact
from corsi.substrate.sandbox.payload import TASK_DIRECTORY

WORKSPACE_ARCHIVE = "/opt/corsi-git-workspace.tar.gz"
PATCH_RESULT = "git_patch"
LEGACY_PATCH_RESULT = "swebench-model.patch"

WORKSPACE_STORE = "CORSI_GIT_WORKSPACE_ARTIFACTS"
LEGACY_WORKSPACE_STORE = "CORSI_SWEBENCH_WORKSPACE_ARTIFACTS"


def _git_executable() -> Path:
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("Git is required to prepare a repository workspace")
    return Path(executable).absolute()


def workspace_store_environment():
    """Prefer the current store name and accept the previous deployment setting."""
    if not environment_value(WORKSPACE_STORE) and environment_value(LEGACY_WORKSPACE_STORE):
        return LEGACY_WORKSPACE_STORE
    return WORKSPACE_STORE


def workspace_mounts(task):
    """Resolve a frozen checkout from the Broker's trusted artifact store."""
    artifact = task["artifact"]
    environment = workspace_store_environment()
    canonical = environment_value(WORKSPACE_STORE)
    if canonical and environment_value(LEGACY_WORKSPACE_STORE):
        key = artifact.get("key") if isinstance(artifact, dict) else None
        if isinstance(key, str) and re.fullmatch(r"[a-f0-9]{64}", key):
            receipt = Path(canonical) / f"{key}.json"
            # An existing canonical receipt has priority, even if verification fails.
            try:
                receipt.lstat()
            except FileNotFoundError:
                environment = LEGACY_WORKSPACE_STORE
    return artifact_mounts(
        artifact,
        environment=environment,
        target=WORKSPACE_ARCHIVE,
        label="Repository workspace",
    )


def stage_workspace(task, destination: Path, *, timeout: float, archive: Path | None = None) -> Path:
    """Create a private writable checkout and verify its original Git identity."""
    workspace = unpack_artifact(task["artifact"], archive or Path(WORKSPACE_ARCHIVE), destination)
    if export_patch(workspace, task["base_commit"], timeout=timeout):
        raise ValueError("Repository workspace contains changes relative to its base")
    head = (
        subprocess.check_output([_git_executable(), "rev-parse", "HEAD"], cwd=workspace, timeout=timeout)
        .decode("ascii")
        .strip()
    )
    if head != task["base_commit"]:
        raise ValueError("Repository workspace HEAD differs from its frozen base")
    return workspace


def write_patch_result(task, workspace: Path, *, timeout: float) -> None:
    patch = export_patch(workspace, task["base_commit"], timeout=timeout)
    result = Path(TASK_DIRECTORY) / PATCH_RESULT
    stream = NamedTemporaryFile(dir=result.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(patch)
        temporary.replace(result)
    finally:
        temporary.unlink(missing_ok=True)


def export_patch(workspace: Path, base_commit: str, *, timeout: float) -> bytes:
    """Export tracked and non-ignored changes without touching the checkout index."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_commit):
        raise ValueError("Expected a full Git base commit")
    deadline = time.monotonic() + timeout
    executable = _git_executable()
    with TemporaryDirectory(prefix="corsi-repository-index-") as temporary:
        environment = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"))

        def git(*args):
            return subprocess.check_output(
                [executable, *args],
                cwd=workspace,
                env=environment,
                timeout=max(0, deadline - time.monotonic()),
            )

        git("read-tree", base_commit)
        git("add", "--all", "--", ".")
        return git(
            "diff",
            "--cached",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            base_commit,
            "--",
        )
