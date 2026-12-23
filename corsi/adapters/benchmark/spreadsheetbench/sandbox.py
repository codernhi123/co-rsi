# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two separate, ephemeral, bounded containers. No submitted code enters the judge."""

import asyncio
import platform
import shutil
import subprocess
import time
import uuid
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.local_docker import docker_environment
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun

IMAGES = {
    "arm64": "python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35",
    "amd64": "python@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217",
}


def image():
    machine = platform.machine().lower()
    return IMAGES[{"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)]


def _cleanup(docker, name, env):
    def control(*args):
        try:
            return subprocess.run([docker, *args], capture_output=True, env=env, timeout=4, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ExecutionUncertain(f"Unconfirmed cleanup of {name}") from exc

    query = ("ps", "-aq", "--no-trunc", "--filter", f"label=corsi.sheet={name}")
    container = control(*query)
    if container:
        key = container.decode("ascii")
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ExecutionUncertain(f"Unexpected Docker identity for {name}")
        control("rm", "--force", key)
        if control(*query):
            raise ExecutionUncertain(f"Container still present for {name}")


async def _run(files, program, timeout):
    docker = shutil.which("docker")
    if not docker:
        raise AdapterError("Docker is required for spreadsheet grading", fatal=True)
    name = "corsi-sheet-" + uuid.uuid4().hex
    with TemporaryDirectory(prefix=name) as folder:
        root = Path(folder)
        for key, payload in files.items():
            (root / key).write_bytes(payload)
            (root / key).chmod(0o444)
        (root / program).write_bytes(Path(__file__).with_name(program).read_bytes())
        (root / program).chmod(0o444)
        root.chmod(0o711)
        cmd = [
            docker,
            "run",
            "--name",
            name,
            "--label",
            f"corsi.sheet={name}",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=32",
            "--cpus=1",
            "--memory=512m",
            "--memory-swap=512m",
            "--log-driver=none",
            "--user=65534:65534",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
            "--workdir=/tmp",
            "--mount",
            f"type=bind,source={root.resolve()},target=/job,readonly",
            image(),
            "python",
            "-I",
            "-B",
            str(PurePosixPath("/job") / program),
        ]
        runner = ProcessRun()
        env = docker_environment()
        try:
            stdout, _ = await runner.execute(
                cmd,
                b"",
                cwd=root,
                env=env,
                timeout=timeout,
                output_limit=8388608,
            )
            if runner.process.returncode:
                raise AdapterError(f"SpreadsheetBench {program} infrastructure failure", fatal=True)
            if runner.stdout_truncated:
                return b""
            return stdout
        finally:
            _cleanup(docker, name, env)


def evaluate(code, initial, expected, position, wheels, timeout):
    if not code or len(code) > 131072:
        return False, "invalid_submission"
    deadline = time.monotonic() + timeout
    if timeout <= 15:
        raise AdapterError("Insufficient SpreadsheetBench grading time", fatal=True)
    candidate = asyncio.run(
        _run({**wheels, "answer.py": code, "input.xlsx": initial}, "submission.py", min(40, timeout - 12))
    )
    if candidate == b"TIMEOUT":
        return False, "submission_timeout"
    if not candidate:
        return False, "missing_output"
    remaining = deadline - time.monotonic() - 6
    if remaining <= 0:
        raise AdapterError("Insufficient time for independent judging", fatal=True)
    private = {"candidate.xlsx": candidate, "expected.xlsx": expected, "position.txt": position.encode()}
    verdict = asyncio.run(_run({**wheels, **private}, "cells.py", remaining))
    if verdict not in (b"PASS\n", b"FAIL\n"):
        raise AdapterError("Missing trusted SpreadsheetBench verdict", fatal=True)
    return verdict == b"PASS\n", "graded"
