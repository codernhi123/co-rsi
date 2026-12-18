# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run snapshot hooks through a JSON file protocol."""

import base64
import json
import logging
import math
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from corsi.contracts.models import FileState, validate_relative_path
from corsi.substrate.storage._archive_storage import open_regular

from .client import SandboxError
from .payload import MAX_INLINE_BYTES, decode_files, pack_files

_LOG = logging.getLogger(__name__)
_INPUT = "hook-input.json"
_RESULT = "hook-result.json"
_RUNNER = """
import importlib.util
import json
import pathlib
import sys

root, entrypoint, function_name = sys.argv[1:]
root = pathlib.Path(root)
path = root / entrypoint
payload = json.loads((root / "hook-input.json").read_text(encoding="utf-8"))
spec = importlib.util.spec_from_file_location("corsi_snapshot_hook", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
sys.path.extend(dict.fromkeys((str(path.parent), str(root))))
spec.loader.exec_module(module)
result = getattr(module, function_name)(payload)
(root / "hook-result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
"""


class SandboxHookError(RuntimeError):
    """The hook could not be dispatched or did not produce a valid JSON result."""


def _hook_files(snapshot_files, entrypoint, payload, function_name, timeout):
    validate_relative_path(entrypoint)
    if not entrypoint.endswith(".py") or entrypoint not in snapshot_files:
        raise ValueError("Hook entrypoint must be a snapshot .py file")
    if not isinstance(function_name, str) or not function_name.isidentifier():
        raise ValueError("Invalid hook function name")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Hook timeout must be finite and positive")
    files = {}
    for name, state in snapshot_files.items():
        validate_relative_path(name)
        if name.split("/")[0] in (_INPUT, _RESULT):
            raise ValueError("Snapshot overlaps a reserved hook path")
        content = state.content if isinstance(state, FileState) else state
        if not isinstance(content, bytes):
            raise ValueError("Hook snapshots require regular file bytes")
        files[name] = content
    if any(parent.as_posix() in files for name in files for parent in Path(name).parents):
        raise ValueError("Overlapping hook snapshot files")
    files[_INPUT] = json.dumps(payload, allow_nan=False).encode("utf-8")
    return files


def build_sandbox_hook_request(
    run_id, execution_id, snapshot_files, entrypoint, payload, *,
    function_name="run", timeout=10.0, image="corsi-task", gateway_ref="none",
):
    """Build the wire request for a Broker supporting snapshot hooks."""
    try:
        files = _hook_files(snapshot_files, entrypoint, payload, function_name, timeout)
        encoded = {name: base64.b64encode(data).decode("ascii") for name, data in files.items()}
        # The Broker wire format is a base64 manifest. Check that it can be packed as regular files.
        pack_files(encoded)
        return dict(
            run_id=run_id,
            execution_id=execution_id,
            task_id=execution_id,
            profile="container",
            sandbox_hook=True,
            image=image,
            gateway_ref=gateway_ref,
            deadline=time.time() + timeout,
            argv=["/opt/corsi-env/bin/python", "-I", "-B", "-c", _RUNNER, "/tmp/task", entrypoint, function_name],
            files=encoded,
            result_paths=[_RESULT],
        )
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise SandboxHookError(f"Invalid hook request: {exc}") from exc


def _run_local(files, entrypoint, function_name, timeout):
    with TemporaryDirectory(prefix="corsi-hook-") as directory:
        root = Path(directory).resolve()
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", _RUNNER, str(root), entrypoint, function_name],
            cwd=root,
            env={"PYTHONNOUSERSITE": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
        with open_regular(root, _RESULT) as stream:
            return stream.read(MAX_INLINE_BYTES + 1)


def run_sandbox_hook(
    snapshot_files,
    entrypoint,
    payload,
    *,
    function_name="run",
    timeout=10.0,
    broker_client=None,
    allow_local=True,
    run_id="hook",
    execution_id=None,
):
    """Return a strict JSON value. Local interpreter isolation retains OS permissions."""
    try:
        if broker_client is None:
            if not allow_local:
                raise SandboxHookError("Local sandbox hook execution is disabled; provide a broker_client")
            _LOG.warning("Running sandbox hook %s in local interpreter without OS/network isolation", entrypoint)
            files = _hook_files(snapshot_files, entrypoint, payload, function_name, timeout)
            raw = _run_local(files, entrypoint, function_name, timeout)
        else:
            request = build_sandbox_hook_request(
                run_id, execution_id if execution_id is not None else uuid4().hex,
                snapshot_files, entrypoint, payload, function_name=function_name, timeout=timeout,
            )
            receipt = broker_client.execute(request)
            result = receipt["result"]
            if result.get("timed_out") or result["exit_code"] != 0:
                raise SandboxHookError("Broker hook failed or timed out")
            raw = decode_files(result["files"])[_RESULT]
        if len(raw) > MAX_INLINE_BYTES:
            raise ValueError("Hook result exceeds the sandbox file limit")
        result = json.loads(raw.decode("utf-8"))
        json.dumps(result, allow_nan=False)
        return result
    except subprocess.TimeoutExpired as exc:
        raise SandboxHookError("Hook timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise SandboxHookError(f"Hook exited with status {exc.returncode}") from exc
    except (SandboxError, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise SandboxHookError(f"Invalid or unavailable hook result: {exc}") from exc
