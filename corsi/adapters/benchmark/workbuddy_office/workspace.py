# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Office task images and complete, isolated snapshot handoff."""

import asyncio
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from corsi.adapters.benchmark.harbor.image_builder import DockerCliImageBuilder
from corsi.adapters.benchmark.pinned_data import digest
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.sandbox.backends.protocol import CopyOutRejected, SandboxBackend, SandboxSpec, SnapshotCapable
from corsi.substrate.sandbox.backends.registry import create_backend
from corsi.substrate.sandbox.control.session import active_sandbox_session
from corsi.substrate.sandbox.payload import sanitize_copy_out_tar

from . import verifier


def task_image(task, image, builder=None):
    """Reuse only the authenticated public initialization steps, never tests or pip installs."""
    source = task / "environment"
    instructions = (source / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    steps = [f"FROM {image}", "WORKDIR /workspace", 'RUN test -z "$(ls -A /workspace)"']
    for line in instructions.splitlines():
        command = line.strip()
        if command.startswith(("COPY ", "RUN tar ", "RUN mkdir ", "RUN git ")):
            steps.append(command)
    recipe = "\n".join(steps) + "\n"
    if not all(key in recipe for key in ("RUN tar xzf", "/workspace/output", "git init")):
        raise ValueError("Unsupported Office task initialization")
    with TemporaryDirectory(prefix="office-build-") as tmp:
        environment = Path(tmp) / "environment"
        shutil.copytree(source, environment)
        (environment / "Dockerfile").write_text(recipe, encoding="utf-8", newline="\n")
        resolver = builder or DockerCliImageBuilder(tag_prefix="corsi-office")
        frozen = resolver.resolve_image(Path(tmp), None, task_id=task.name)
        if not frozen:
            raise ValueError("Missing Office task image")
        return frozen


def acquire(settings):
    name, options = settings["sandbox_backend"], settings["sandbox_options"]
    session = active_sandbox_session()
    if session and not options and session.backend_name == name:
        return session.backend
    return create_backend(name, **options)


@asynccontextmanager
async def _owned(backend, handle):
    uncertain = False
    try:
        yield handle
    except ExecutionUncertain:
        uncertain = True
        raise
    finally:
        if not uncertain:
            try:
                confirmed = await backend.destroy(handle)
            except Exception as exc:
                raise ExecutionUncertain("Office sandbox cleanup failed") from exc
            if not confirmed:
                raise ExecutionUncertain("Office sandbox cleanup not confirmed")


class InvalidWorkspace(ValueError):
    """The candidate produced a workspace that cannot be safely graded."""


async def _workspace(backend: SandboxBackend, handle: str) -> bytes:
    try:
        raw, metadata = await backend.copy_out(handle, ["/workspace"], allow_nested_git=True)
    except CopyOutRejected as exc:
        raise InvalidWorkspace(str(exc)) from exc
    if metadata.get("rejected"):
        raise InvalidWorkspace("Incomplete Office workspace")
    try:
        return sanitize_copy_out_tar(raw, allowed_prefixes=["workspace"], allow_nested_git=True)[0]
    except ValueError as exc:
        raise InvalidWorkspace(str(exc)) from exc


@asynccontextmanager
async def owned_snapshot(backend, manifest):
    ref = manifest.snapshot_ref
    if not isinstance(backend, SnapshotCapable):
        raise ValueError("Office requires a snapshot backend")
    uncertain = False
    try:
        yield
    except ExecutionUncertain:
        uncertain = True
        raise
    finally:
        if not uncertain:
            try:
                await backend.delete_snapshot(ref)
            except Exception as exc:
                raise ExecutionUncertain("Office snapshot cleanup failed") from exc


async def grade_snapshot(backend, manifest, settings, task_dir, timeout, audit):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    def remaining():
        seconds = deadline - loop.time()
        if seconds <= 0:
            raise TimeoutError("Office grading deadline exceeded")
        return seconds

    ref = manifest.snapshot_ref
    spec = SandboxSpec(
        run_id=manifest.run_id,
        execution_id=f"office-{uuid4().hex}",
        role="verifier",
        isolation_level="runc",
        network_mode="no-network",
        working_dir="/workspace",
        cpu_quota_cores=2,
        memory_limit_bytes=4096 * 1024 * 1024,
        image=settings["image"],
        env_whitelist={"PYTHONSAFEPATH": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    await backend.preflight(spec.isolation_level)
    async with _owned(backend, await backend.create_offline_from_snapshot(ref, spec)) as candidate:
        workspace = await _workspace(backend, candidate)
    audit["workspace_sha256"] = digest(workspace)
    remaining()
    async with _owned(backend, await backend.create(spec)) as clean:
        check = await backend.exec(
            clean,
            ["bash", "-ec", 'test -d /workspace && test ! -L /workspace && test -z "$(ls -A /workspace)"'],
            command_id="office-clean",
            timeout_sec=min(remaining(), 30),
        )
        if check.exit_code or check.timed_out:
            raise ValueError("Office verifier requires an empty /workspace")
        await backend.copy_in(clean, workspace, "/")
        return await verifier.verify(
            backend,
            clean,
            task_dir,
            scoring=settings["scoring"],
            judge_model=settings["judge_model"],
            timeout=remaining(),
        )
