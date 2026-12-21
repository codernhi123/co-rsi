# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run official AppWorld scoring separately from the candidate's environment."""

import asyncio
import json
import shutil
from pathlib import Path
from tempfile import mkdtemp

from corsi.contracts.benchmark import AdapterError
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun, minimal_environment

from . import session
from .data import VERSION


def score_state(python, bundles, state, task_id, *, timeout):
    async def execute():
        root = Path(mkdtemp(prefix="corsi-appworld-grade-"))
        process = ProcessRun()
        request = dict(
            operation="grade",
            root=str(root),
            version=VERSION,
            bundles=bundles,
            state=state,
            identity=dict(task_id=task_id),
        )
        try:
            stdout, _ = await process.execute(
                [python, "-I", "-B", str(Path(session.__file__).resolve())],
                json.dumps(request).encode(),
                cwd=root,
                env=minimal_environment(),
                timeout=timeout,
                output_limit=1024 * 1024,
                fail_on_output_limit=True,
            )
            if process.process.returncode:
                raise AdapterError("AppWorld official scorer failed", fatal=True)
            return json.loads(stdout)
        finally:
            if process.process is None or process.state["scope_closed"]:
                shutil.rmtree(root)
            else:
                raise ExecutionUncertain(f"AppWorld scoring cleanup unconfirmed: {root}")

    return asyncio.run(execute())
