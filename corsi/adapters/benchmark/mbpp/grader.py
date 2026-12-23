# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated Docker-based Python grader for original MBPP tasks."""

import asyncio
import json
import math
import os
import platform
import re
import secrets
import shutil
import time
import uuid

from corsi.adapters.benchmark.local_docker import docker_environment
from corsi.adapters.benchmark.pinned_data import digest
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun

# Same Python 3.12 image manifests as the Polyglot and SpreadsheetBench sandboxes.
DOCKER_IMAGE = (
    "python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35"
    if platform.machine().lower() in ("arm64", "aarch64")
    else "python@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217"
)
MEMORY_LIMIT, CPU_LIMIT, PIDS_LIMIT = "256m", "1", "64"
TMPFS_SPEC, CONTAINER_USER = "/tmp:rw,noexec,nosuid,nodev,size=16m", "65534:65534"
CLEANUP_TIMEOUT, CLEANUP_POLL_INTERVAL, RETURN_MARGIN = 10.0, 0.05, 1.0

_FENCE_BLOCK_RE = re.compile(
    r"^[ \t]*```[ \t]*([^\s`]*)[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL
)
_FENCE_LINE_RE = re.compile(r"^[ \t]*```", re.MULTILINE)

_WORKER = """
import json, sys, types
def literal(value):
    if isinstance(value, dict):
        return {literal(k): literal(v) for k, v in value.items()}
    for kind in (list, tuple, set):
        if isinstance(value, kind):
            return kind(literal(item) for item in value)
    return value


class Node:
    def __init__(self, value):
        self.val = self.data = self.key = value
        self.left = self.right = None


data = json.load(sys.stdin)
output, sys.stdout = sys.stdout, sys.stderr
module = types.ModuleType("__mbpp_submission__")
sys.modules[module.__name__] = module
ns = module.__dict__
if "Node(" in data["test_setup_code"]:
    ns["Node"] = Node
exec(compile(data["code"], "<submission>", "exec"), ns)
if not callable(ns.get(data["entry_point"])):
    sys.exit(1)
exec(compile(data["test_setup_code"], "<setup>", "exec"), ns)
for call in data["calls"]:
    print(repr(literal(eval(call, ns))), file=output)
""".strip()

# Keep expected values and the verdict in the supervisor. Only pass call expressions to the worker.
_CONTAINER_RUNNER = f"WORKER = {_WORKER!r}\n" + """
import ast, ctypes, json, subprocess, sys, tempfile


def _main():
    if sys.platform == "linux" and ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        sys.exit(1)
    data = json.load(sys.stdin)
    token, timeout = data.pop("token"), data.pop("timeout")

    def _emit(event, tests_run=0):
        print(json.dumps(dict(token=token, event=event, tests_run=tests_run)), flush=True)

    expected, data["calls"] = [], []
    for test in data.pop("test_list"):
        comparison = ast.parse(test.strip()).body[0].test
        if len(comparison.ops) != 1 or not isinstance(comparison.ops[0], ast.Eq):
            sys.exit(1)
        data["calls"].append(ast.unparse(comparison.left))
        rhs = comparison.comparators[0]
        if isinstance(rhs, ast.Call) and ast.unparse(rhs.func) == "sys.getsizeof":
            expected.append(sys.getsizeof(ast.literal_eval(rhs.args[0])))
        else:
            expected.append(ast.literal_eval(rhs))
    _emit("started")
    try:
        with tempfile.TemporaryFile() as output:
            proc = subprocess.run([sys.executable, "-I", "-B", "-c", WORKER],
                input=json.dumps(data).encode(), timeout=timeout, stdout=output, stderr=subprocess.DEVNULL)
            output.seek(0)
            raw = output.read(1048577)
            lines = raw.splitlines()
            valid = not proc.returncode and len(raw) <= 1048576 and len(lines) == len(expected)
            passed = valid and [ast.literal_eval(line.decode()) for line in lines] == expected
    except OSError:
        _emit("unavailable")
        sys.exit(1)
    except (ValueError, SyntaxError, RecursionError, subprocess.TimeoutExpired):
        passed = False
    _emit("passed" if passed else "failed", len(expected) if passed else 0)
    sys.exit(0 if passed else 1)


_main()
"""


def extract_code(answer: str) -> str | None:
    """Extract candidate Python source from raw code or a single python markdown fence."""
    if not isinstance(answer, str):
        raise TypeError("answer must be a string")
    stripped = answer.strip()
    if not stripped:
        return None
    if stripped.startswith("```"):
        if len(_FENCE_LINE_RE.findall(stripped)) != 2:
            return None
        match = _FENCE_BLOCK_RE.fullmatch(stripped)
        if match is None or match.group(1).lower() not in ("python", "py"):
            return None
        body = match.group(2)
        return body if body.strip() else None
    return answer


def _validate_timeout(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError("timeout must be a positive finite number")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a positive finite number")
    return value


def _validate_reference(reference: object) -> tuple[str, str, list[str]]:
    if not isinstance(reference, dict):
        raise TypeError("reference must be a dict")
    entry_point = reference.get("entry_point")
    if not isinstance(entry_point, str) or not entry_point.isidentifier():
        raise ValueError("reference.entry_point must be a valid Python identifier")
    test_setup_code = reference.get("test_setup_code")
    if not isinstance(test_setup_code, str):
        raise ValueError("reference.test_setup_code must be a string")
    test_list = reference.get("test_list")
    if not isinstance(test_list, list) or not test_list or not all(isinstance(t, str) and t.strip() for t in test_list):
        raise ValueError("reference.test_list must be a non-empty list of assertion strings")
    return entry_point, test_setup_code, list(test_list)


_DOCKER_FLAG_PAIRS = (
    ("--pull", "never"), ("--network", "none"), ("--tmpfs", TMPFS_SPEC), ("--user", CONTAINER_USER),
    ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges:true"), ("--cpus", CPU_LIMIT),
    ("--ulimit", "nofile=512:512"), ("--ulimit", "fsize=2097152:2097152"),
    ("--memory", MEMORY_LIMIT), ("--memory-swap", MEMORY_LIMIT), ("--pids-limit", PIDS_LIMIT),
)


def _build_docker_command(docker_bin: str, container_name: str) -> list[str]:
    cmd = [docker_bin, "run", "--rm", "-i", "--name", container_name, "--read-only", "--log-driver=none"]
    for flag, value in _DOCKER_FLAG_PAIRS:
        cmd.extend((flag, value))
    cmd.extend((DOCKER_IMAGE, "python3", "-I", "-B", "-u", "-c", _CONTAINER_RUNNER))
    return cmd


def _effective_timeout(total_timeout: float) -> float:
    try:
        env_deadline = float(os.environ["CORSI_EXECUTION_DEADLINE"])
    except (KeyError, ValueError):
        return total_timeout
    if not math.isfinite(env_deadline):
        return total_timeout
    remaining = env_deadline - time.time()
    if remaining <= 0:
        raise RuntimeError("MBPP isolated grader deadline expired")
    return min(total_timeout, remaining)


def _timeout_budget(total_timeout: float) -> tuple[float, float]:
    cleanup_budget = min(CLEANUP_TIMEOUT, total_timeout * 0.25)
    return_margin = min(RETURN_MARGIN, total_timeout * 0.05)
    return total_timeout - cleanup_budget - return_margin, cleanup_budget


def _docker(cmd, *, timeout, data=b""):
    run = ProcessRun()
    received = bytearray()
    try:
        stdout, stderr = asyncio.run(run.execute(
            cmd, data, cwd="/", env=docker_environment(), timeout=timeout,
            output_limit=8192, fail_on_output_limit=True, on_stdout=received.extend,
        ))
    except TimeoutError:
        return dict(code=-1, stdout=bytes(received), stderr=b"", timed_out=True)
    return dict(code=run.state["returncode"], stdout=stdout, stderr=stderr, timed_out=False)


def runtime():
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError("docker executable not found")
    result = _docker([docker, "image", "inspect", "--format", "{{.Id}}", DOCKER_IMAGE], timeout=10)
    image_id = result["stdout"].strip()
    if result["code"] or not re.fullmatch(rb"sha256:[0-9a-f]{64}", image_id):
        raise RuntimeError("Pinned MBPP Docker image unavailable")
    return dict(image=DOCKER_IMAGE, image_id=image_id.decode(), runner=digest(_CONTAINER_RUNNER.encode()))


def _cleanup_container(docker_bin, name, *, timeout, force):
    deadline = time.monotonic() + timeout

    def control(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExecutionUncertain(f"Timed out cleaning up MBPP container {name}")
        return _docker([docker_bin, *args], timeout=remaining)

    try:
        while True:
            if force:
                result = control("rm", "-f", name)
                error = result["stderr"].lower()
                if result["timed_out"]:
                    raise ExecutionUncertain(f"Timed out cleaning up MBPP container {name}")
                if result["code"] and b"no such container" not in error and b"already in progress" not in error:
                    raise ExecutionUncertain(f"Failed to clean up MBPP container {name}")
            check = control("ps", "-aq", "--filter", f"name=^/{name}$")
            if check["code"] or check["timed_out"]:
                raise ExecutionUncertain(f"Cannot verify cleanup of MBPP container {name}")
            if not check["stdout"].strip():
                return
            force = True
            time.sleep(max(0, min(CLEANUP_POLL_INTERVAL, deadline - time.monotonic())))
    except ExecutionUncertain:
        raise
    except (OSError, RuntimeError) as exc:
        raise ExecutionUncertain(f"Failed to clean up MBPP container {name}") from exc


def _parse_events(stdout_bytes: object, token: str) -> tuple[bool, dict[str, object] | None]:
    started, final_event = False, None
    if not isinstance(stdout_bytes, bytes):
        return False, None
    for raw_line in stdout_bytes.decode("utf-8", errors="replace").splitlines():
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("token") != token:
            continue
        event = record.get("event")
        if event == "started":
            started = True
        elif event == "unavailable":
            raise RuntimeError("MBPP isolated worker unavailable")
        elif event in ("passed", "failed"):
            final_event = record
    return started, final_event


def _evaluate_result(result: dict[str, object], *, token: str, expected_tests: int) -> bool:
    exit_code = result.get("code")
    started, final_event = _parse_events(result.get("stdout"), token)
    if not started:
        raise RuntimeError(f"MBPP isolated grader unavailable (exit {exit_code})")
    if final_event is None or exit_code != 0:
        return False
    return final_event.get("event") == "passed" and final_event.get("tests_run") == expected_tests


def grade_code(answer: str, reference: dict, *, timeout: float) -> bool:
    """Grade candidate Python code against MBPP reference tests inside an isolated Docker container."""
    total_timeout = _validate_timeout(timeout)
    entry_point, test_setup_code, test_list = _validate_reference(reference)
    code = extract_code(answer)
    if code is None:
        return False

    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("docker executable not found")
    effective_timeout = _effective_timeout(total_timeout)
    run_timeout, cleanup_budget = _timeout_budget(effective_timeout)
    outer_deadline = time.monotonic() + effective_timeout
    container_name = f"corsi-mbpp-{uuid.uuid4().hex}"
    token = secrets.token_hex(32)
    payload = json.dumps(
        dict(
            token=token, code=code, test_setup_code=test_setup_code, test_list=test_list,
            entry_point=entry_point, timeout=run_timeout - min(3.0, run_timeout * 0.25),
        )
    ).encode("utf-8")
    docker_cmd = _build_docker_command(docker_bin, container_name)

    force = True
    try:
        result = _docker(docker_cmd, timeout=run_timeout, data=payload)
        if result["timed_out"]:
            if not _parse_events(result["stdout"], token)[0]:
                raise RuntimeError("MBPP isolated grader startup timed out")
            return False
        status = result["code"]
        if status < 0 or (status and re.search(
            rb"^(?:docker: )?(?:Error response from daemon:|Cannot connect to the Docker daemon|error during connect:)",
            result["stderr"], re.IGNORECASE | re.MULTILINE,
        )):
            raise RuntimeError(f"MBPP isolated grader Docker failure (exit {status})")
        passed = _evaluate_result(result, token=token, expected_tests=len(test_list))
        force = False
        return passed
    finally:
        remaining = min(cleanup_budget, outer_deadline - time.monotonic())
        _cleanup_container(docker_bin, container_name, timeout=remaining, force=force)
