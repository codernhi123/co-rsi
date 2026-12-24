# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded external commands for adapters and environment probes."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path


def run(command, *, cwd=None, timeout, env=None):
    """Run one command to completion and kill its process tree on the deadline.

    ``stdout`` and ``stderr`` are returned as text decoded with the local
    filesystem encoding. A timeout is reported explicitly instead of raising, so
    callers can distinguish an exhausted candidate from a facility error.
    """
    result = run_binary(command, cwd=cwd, timeout=timeout, env=env)
    return dict(result, stdout=_text(result["stdout"]), stderr=_text(result["stderr"]))


def run_binary(command, *, cwd=None, timeout, env=None, data=None):
    """Preserve archive bytes and run in a dedicated POSIX session."""
    options = dict(
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    process = subprocess.Popen([str(part) for part in command], **options)
    try:
        out, err = process.communicate(input=data, timeout=timeout)
        return dict(code=process.returncode, stdout=out, stderr=err, timed_out=False)
    except subprocess.TimeoutExpired:
        terminate(process)
        out, err = process.communicate()
        return dict(code=process.returncode, stdout=out, stderr=err, timed_out=True)


def terminate(process):
    """Kill the process and its descendants before the adapter returns."""
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        process.kill()
    except OSError:
        pass


def bash_command(script):
    """Wrap a shell snippet for the local platform (POSIX or Windows)."""
    if os.name == "nt":
        return ["powershell", "-NoProfile", "-Command", script]
    return ["bash", "-lc", script]


def _text(data):
    return (data or b"").decode(sys.getfilesystemencoding() or "utf-8", "replace")


def run_supervised(arguments, *, cancelled=lambda: False, timeout=600, data=b""):
    """Run a cancellable command with bounded output and confirmed process cleanup."""
    from corsi.substrate.process.supervision import ProcessRun

    async def invoke():
        process_run = ProcessRun()
        task = asyncio.create_task(
            process_run.execute(
                [str(value) for value in arguments],
                data,
                cwd=Path.cwd(),
                env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
                timeout=timeout,
                output_limit=4 * 1024 * 1024,
                fail_on_output_limit=True,
            )
        )
        while not task.done():
            if cancelled():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                raise InterruptedError("Backend preparation cancelled")
            await asyncio.wait([task], timeout=0.1)
        output, errors = await task
        if process_run.cleanup_error or process_run.process.returncode:
            from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

            detail = redact_text((output + errors).decode("utf-8", errors="replace"), secrets_from())[-2500:]
            raise RuntimeError(f"Backend tool failed: {Path(str(arguments[0])).name}; " + detail)
        return output.decode("utf-8").strip()

    return asyncio.run(invoke())


_SUBPROCESS_RUNNER = (
    "import importlib, json, sys\n"
    "mod_name, fn_name = sys.argv[1], sys.argv[2]\n"
    "payload = json.loads(sys.stdin.read())\n"
    "mod = importlib.import_module(mod_name)\n"
    "fn = getattr(mod, fn_name)\n"
    "result = fn(payload)\n"
    "print(json.dumps(result), flush=True)\n"
)


def run_operator_in_subprocess(
    module_name: str,
    fn_name: str,
    payload: dict[str, object],
    *,
    timeout_sec: float = 30.0,
    pythonpath: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
    extra_allowlist: Sequence[str] = (),
) -> dict[str, object]:
    """Run an operator function in a stripped-env subprocess with process-group kill on timeout."""
    from corsi.substrate.storage.policy_guard import ExecEnvPolicy

    env = ExecEnvPolicy.sanitize_env(
        os.environ,
        extra_allowlist=extra_allowlist,
        disable_local_hooks=True,
    )
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in pythonpath)
    if extra_env:
        for key, value in extra_env.items():
            env[str(key)] = str(value)

    cmd = [sys.executable, "-c", _SUBPROCESS_RUNNER, module_name, fn_name]
    result = run_binary(
        cmd,
        timeout=timeout_sec,
        env=env,
        data=json.dumps(payload).encode("utf-8"),
    )
    if result["timed_out"]:
        raise TimeoutError(f"Operator {module_name}.{fn_name} timed out after {timeout_sec}s")

    stderr_text = (result["stderr"] or b"").decode("utf-8", "replace")
    if result["code"] != 0:
        raise RuntimeError(
            f"Operator subprocess {module_name}.{fn_name} failed with exit code {result['code']}: {stderr_text.strip()}"
        )

    parsed = json.loads((result["stdout"] or b"").decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Operator {module_name}.{fn_name} must return a JSON object, got {type(parsed).__name__}")
    return parsed
