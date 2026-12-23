# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Container payload bridge for one external coding-Agent edit."""

import base64
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from .client import client_from_environment
from .payload import MAX_INLINE_BYTES, decode_files, relative_path

_RUNNER = """import json, os, pathlib, subprocess, sys
request=json.loads(pathlib.Path('/tmp/task/command.json').read_text())
temporary=pathlib.Path('/tmp/task/state/tmp')
temporary.mkdir(parents=True,exist_ok=True)
env=dict(os.environ)
env.update({name:str(temporary) for name in ('TMPDIR','TMP','TEMP','CORSI_AGENT_TMP')})
with pathlib.Path('/tmp/task/state/agent.log').open('wb') as log:
 child=subprocess.Popen(request['argv'],cwd=request['cwd'],stdin=subprocess.PIPE if r\
equest['stdin'] is not None else subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,env=env)
 child.communicate(None if request['stdin'] is None else request['stdin'].encode())
sys.exit(child.returncode)
"""


def execute_edit(config, command, root, context, *, client=None, task=None, record_result=True):
    root = Path(root)
    host_root, task_root = str(root), "/tmp/task"
    files, total = {}, 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Agent payload cannot contain links")
        if path.is_file():
            name = relative_path(path.relative_to(root).as_posix())
            with path.open("rb") as stream:
                data = stream.read(MAX_INLINE_BYTES - total + 1)
            total += len(data)
            if total > MAX_INLINE_BYTES:
                raise ValueError("Agent payload exceeds sandbox limit")
            if name == "state/TASK.md":
                data = data.decode().replace(host_root, task_root).encode()
            files[name] = base64.b64encode(data).decode()
    launch = dict(
        argv=[part.replace(host_root, task_root) for part in command["argv"]],
        cwd=command["workspace"].replace(host_root, task_root),
        stdin=None if command["stdin"] is None else command["stdin"].replace(host_root, task_root),
    )
    files["command.json"] = base64.b64encode(json.dumps(launch).encode()).decode()
    if task is not None:
        files["corsi-task-request.json"] = base64.b64encode(json.dumps(task).encode()).decode()
    decode_files(files)
    execution_id = os.environ.get("CORSI_EXECUTION_ID") or str(uuid.uuid4())
    from corsi.substrate.sandbox.options import request_options

    request = dict(
        run_id=context.config["run_id"],
        execution_id=execution_id + ":edit",
        task_id=context.call_id,
        profile="container",
        image=config["sandbox"]["image"],
        gateway_ref=config["sandbox"]["gateway_ref"],
        **request_options(config["sandbox"]),
        argv=["/opt/corsi-env/bin/python", "-c", _RUNNER],
        files=files,
        result_paths=["workspace", "state"],
        deadline=min(
            time.time() + config["timeout"],
            float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf")),
        ),
    )
    if client is None:
        client = client_from_environment()
    observed = client.execute(request)
    if any(observed.get(key) != request.get(key) for key in ("run_id", "execution_id", "task_id")):
        raise ValueError("Agent result belongs to a different sandbox execution")
    result = observed["result"]
    record = observed
    if not record_result:
        record = {key: value for key, value in observed.items() if key != "result"}
    context.record("agentic-sandbox", record)
    audit = json.loads(decode_files(result["audit"])["corsi-gateway-audit.json"])
    context.record("agentic-gateway-usage", audit)
    failed = dict(status="failed", reason="Container Agent failed or violated gateway policy")
    if not observed.get("cleanup_confirmed") or result["timed_out"] or result["exit_code"] != 0:
        return failed
    if audit.get("budget_exhausted"):
        return dict(status="failed", reason="Model call budget exhausted")
    if audit["violations"] or any(row.get("error") for row in audit["records"]):
        return failed
    contents = decode_files(result["files"])
    # Imported paths are regular, bounded and confined to these owned staging trees.
    for name in contents:
        if not name.startswith(("workspace/", "state/")):
            raise ValueError("Agent result escaped its staging trees")
    for name in ("workspace", "state"):
        shutil.rmtree(root / name)
        (root / name).mkdir()
    for name, data in contents.items():
        path = root / relative_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return dict(status="completed", value=dict(code=result["exit_code"]))
