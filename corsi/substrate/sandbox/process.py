# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted command payloads under the existing ProcessExecutor lifecycle."""

import base64
import hashlib
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .payload import MAX_INLINE_BYTES, decode_files, relative_path


class Command:
    @staticmethod
    def run(request, workspace):
        root = Path(workspace)
        root.mkdir(parents=True, exist_ok=False)
        for name, data in decode_files(request["files"]).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        process = subprocess.Popen(
            request["argv"],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        outputs = [bytearray(), bytearray()]
        truncated = [False, False]

        def drain(stream, output, index):
            with stream:
                while True:
                    data = stream.read(65536)
                    if not data:
                        break
                    if len(output) + len(data) > MAX_INLINE_BYTES:
                        truncated[index] = True
                    if len(output) < MAX_INLINE_BYTES:
                        output.extend(data[: MAX_INLINE_BYTES - len(output)])

        output_streams = zip((process.stdout, process.stderr), outputs, strict=True)
        threads = [
            threading.Thread(target=drain, args=(stream, output, index))
            for index, (stream, output) in enumerate(output_streams)
        ]
        for thread in threads:
            thread.start()
        process.wait()
        for thread in threads:
            thread.join()
        files = {}
        for name in request["result_paths"]:
            relative_path(name)
            path = root / name
            candidates = sorted(path.rglob("*")) if path.is_dir() else [path]
            for item in candidates:
                if item.is_symlink() or any(p.is_symlink() for p in item.parents if p != root.parent):
                    raise ValueError("Sandbox result contains links")
                if item.is_file():
                    with item.open("rb") as stream:
                        data = stream.read(MAX_INLINE_BYTES + 1)
                    if len(data) > MAX_INLINE_BYTES:
                        raise ValueError("Sandbox result exceeds limit")
                    files[item.relative_to(root).as_posix()] = base64.b64encode(data).decode()
                    decode_files(files)
                elif not item.is_dir():
                    raise ValueError("Sandbox result is not a regular file")
        return dict(
            exit_code=process.returncode,
            stdout=base64.b64encode(outputs[0]).decode(),
            stderr=base64.b64encode(outputs[1]).decode(),
            files=files,
            logs_truncated=any(truncated),
        )


def execute(request, directory, cancelled):
    from corsi.substrate.execution.supervisor import ProcessExecutor, decode

    directory = Path(directory)
    execution_key = json.dumps([request["run_id"], request["execution_id"]])
    token = hashlib.sha256(execution_key.encode()).hexdigest()
    workspace = directory / (token + "-workspace")
    remaining = request["deadline"] - time.time()
    executor = ProcessExecutor(directory / "executions")
    if remaining <= 0 and not (executor.directory / token / "request.json").exists():
        raise TimeoutError("Sandbox deadline reached")
    recovered = executor.execute(
        execution_key,
        dict(module=__name__, name="Command"),
        "run",
        [request, str(workspace)],
        timeout=max(0.001, remaining),
        deadline=request["deadline"],
        cancelled=cancelled,
    )
    result = dict(
        profile="process",
        execution_id=request["execution_id"],
        status=recovered["status"],
        execution=recovered.get("execution"),
        cleanup_confirmed=False,
    )
    if recovered["status"] == "completed":
        result["result"] = decode(recovered["value"])
    if workspace.exists():
        shutil.rmtree(workspace)
    result["cleanup_confirmed"] = True
    return result
