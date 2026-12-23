"""Isolated grading transport. Candidate bytes are sent only on Docker stdin."""

import asyncio
import math
import platform
import re
import shutil
import time
import uuid
from pathlib import Path

from corsi.adapters.benchmark.local_docker import docker_environment as _docker_environment
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun

from .data import LANGUAGES, safe_path

PYTHON_IMAGE = (
    "python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35"
    if platform.machine().lower() in ("arm64", "aarch64")
    else "python@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217"
)
TOOLCHAIN_IMAGE = "corsi-polyglot:1"
RUNNER = Path(__file__).with_name("container_runner.py")
MAX_BYTES = 256 * 1024


async def _toolchain_id(timeout):
    code, raw = await _docker(["image", "inspect", "--format", "{{.Id}}", TOOLCHAIN_IMAGE], b"", timeout)
    if code or not re.fullmatch(rb"sha256:[0-9a-f]{64}", raw):
        raise AdapterError("Missing or invalid Polyglot toolchain image", fatal=True)
    return raw.decode("ascii")


def runtime(*, multilingual):
    # Resolve once per preparation. A missing toolchain must stop before any solver calls.
    toolchain = asyncio.run(_toolchain_id(10)) if multilingual else None
    return dict(python=PYTHON_IMAGE, toolchain=toolchain, runner=digest(RUNNER.read_bytes()))


def submission(answer, outputs):
    if len(answer) > MAX_BYTES:
        return None
    try:
        if len(answer.encode()) > MAX_BYTES:
            return None
        files = load_json_strict(answer)
        if not isinstance(files, dict) or set(files) != set(outputs):
            return None
        for body in files.values():
            if not isinstance(body, str) or not body.strip() or b"\0" in body.encode():
                return None
        return files
    except (ValueError, RecursionError):
        return None


def _command(name, image):
    return [
        "run",
        "--pull=never",
        "--rm",
        "-i",
        "--name",
        name,
        "--label",
        f"corsi.polyglot={name}",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--cpus=1",
        "--memory=1g",
        "--memory-swap=1g",
        "--pids-limit=128",
        "--ulimit",
        "nofile=512:512",
        "--ulimit",
        "fsize=67108864:67108864",
        "--log-driver=none",
        "--tmpfs",
        "/work:rw,exec,nosuid,nodev,size=384m,mode=1777",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777",
        "--workdir=/work",
        "--entrypoint=python3",
        image,
        "-I",
        "-B",
        "-c",
        RUNNER.read_text(encoding="utf-8"),
    ]


async def _docker(args, payload, timeout):
    docker = shutil.which("docker")
    if not docker:
        raise AdapterError("Docker CLI unavailable for Polyglot grading", fatal=True)
    env = _docker_environment()
    run = ProcessRun()
    try:
        stdout, _ = await run.execute([docker, *args], payload, cwd="/", env=env, timeout=timeout, output_limit=4096)
    except OSError as exc:
        raise AdapterError("Docker operation unavailable or timed out", fatal=True) from exc
    if run.stdout_truncated:
        raise AdapterError("Unexpected Docker reply size", fatal=True)
    return run.state["returncode"], stdout.strip()


async def _cleanup(name, deadline):
    async def control(args, *, check=True):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExecutionUncertain(f"Polyglot cleanup deadline exceeded for {name}")
        code, output = await _docker(args, b"", remaining)
        if check and code:
            raise ExecutionUncertain(f"Cannot confirm Polyglot cleanup for {name}")
        return output

    query = ["ps", "--all", "--quiet", "--no-trunc", "--filter", f"label=corsi.polyglot={name}"]
    try:
        container = await control(query)
        if container:
            if not re.fullmatch(rb"[0-9a-f]{64}", container):
                raise ExecutionUncertain(f"Ambiguous Polyglot container identity for {name}")
            # --rm may have removed it since ps. The final query must confirm absence.
            await control(["rm", "--force", container.decode()], check=False)
            if await control(query):
                raise ExecutionUncertain(f"Polyglot container still present for {name}")
    except AdapterError as exc:
        raise ExecutionUncertain(f"Cannot confirm Polyglot cleanup for {name}") from exc


async def _grade(fixture, files, timeout, toolchain):
    deadline = time.monotonic() + timeout
    name = "corsi-polyglot-" + uuid.uuid4().hex
    language = fixture["language"]
    image = PYTHON_IMAGE
    if language != "python":
        if not toolchain or await _toolchain_id(min(5, timeout - 10)) != toolchain:
            raise AdapterError("Polyglot toolchain changed since preparation", fatal=True)
        # Using the immutable ID also closes the tag-change window after inspection.
        image = toolchain
    seconds = min(90, deadline - time.monotonic() - 8)
    if seconds <= 0:
        raise AdapterError("Insufficient Polyglot grading time", fatal=True)
    payload = encode(
        dict(
            language=language,
            files={**fixture["files"], **files},
            tests=fixture["tests"],
            seconds=seconds,
        )
    )
    command = _command(name, image)
    # Recheck after serialization and reserve five seconds for cleanup.
    run_timeout = deadline - time.monotonic() - 5
    if run_timeout <= 0:
        raise AdapterError("Insufficient Polyglot grading time", fatal=True)
    try:
        code, stdout = await _docker(command, payload, run_timeout)
    finally:
        await _cleanup(name, deadline)
    # Only the trusted PID 1 can set Docker's exit status. No stdout protocol.
    outcomes = {20: "passed", 21: "failed", 22: "timed_out"}
    if stdout or code not in outcomes:
        raise AdapterError(f"Polyglot Docker image, runtime or test harness failure (exit {code})", fatal=True)
    return outcomes[code]


def run_tests(fixture, files, *, timeout, toolchain=None):
    if not math.isfinite(timeout) or timeout <= 10:
        raise AdapterError("Insufficient Polyglot grading time", fatal=True)
    if fixture["language"] not in LANGUAGES or not fixture["tests"]:
        raise AdapterError("Unsupported or empty Polyglot suite", fatal=True)
    if set(files) != set(fixture["outputs"]) or set(files) & fixture["files"].keys():
        raise AdapterError("Invalid Polyglot implementation paths", fatal=True)
    if not all(safe_path(path) for path in (*files, *fixture["files"])):
        raise AdapterError("Unsafe Polyglot file path", fatal=True)
    if not shutil.which("docker"):
        raise AdapterError("Docker CLI unavailable for Polyglot grading", fatal=True)
    return asyncio.run(_grade(fixture, files, timeout, toolchain))
