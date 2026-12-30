# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Launch the official verifier only in its dedicated Python environment."""

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

from corsi.adapters.benchmark.judge.checks import digest, strict_json
from corsi.adapters.benchmark.judge.client import empty_usage, validate_usage
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.process.supervision import ProcessRun

from . import composite, dataset


def runtime(config):
    python = Path(os.environ.get("WORKBUDDY_JUDGE_PYTHON", ""))
    if not python.is_absolute() or not python.is_file() or not (python.parent.parent / "pyvenv.cfg").is_file():
        raise ValueError("Set WORKBUDDY_JUDGE_PYTHON to an absolute virtual environment interpreter")
    if python.parent.parent.resolve() == Path(sys.prefix).resolve():
        raise ValueError("Use a separate Office judge environment")
    return dict(
        config=config,
        endpoint=digest(composite.endpoint()),
        decoding=dict(**composite.DECODING, max_tokens=config["max_tokens"]),
        archive=dataset.SHA256,
        python=str(python),
    )


class UsageJournal(dict):
    """Preserve completed billable attempts even on cancellation or child failure."""

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        path = Path("usage.tmp")
        path.write_text(json.dumps(self), encoding="utf-8")
        path.replace("usage.json")


def main():
    request = strict_json(sys.stdin.buffer.read().decode())
    root = Path.cwd()
    # This directory contains only verifier sources from the hash-pinned dataset.
    package = root / "plugin/shared"
    if "shared" in sys.modules or not (package / "verifier/__init__.py").is_file():
        raise ImportError("Missing or conflicting Office verifier package")
    spec = importlib.util.spec_from_loader("shared", loader=None, is_package=True)
    spec.submodule_search_locations = [str(package)]
    sys.modules["shared"] = importlib.util.module_from_spec(spec)
    result = composite.judge(
        root,
        request["record"],
        request["deadline"],
        task=request["task"],
        sha=request["sha"],
        settings=request["settings"],
        usage=UsageJournal(empty_usage()),
    )
    (root / "result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


async def judge(root, record, deadline, *, task, sha, settings, usage):
    if runtime(settings["config"]) != settings:
        raise ValueError("Office judge runtime changed")
    allowed = ("WORKBUDDY_JUDGE_BASE_URL", "WORKBUDDY_JUDGE_API_KEY", "CORSI_EXECUTION_SCOPES", "SYSTEMROOT", "WINDIR")
    env = {name: os.environ.get(name) for name in allowed if name in os.environ}
    cache = os.environ.get("WORKBUDDY_JUDGE_CACHE")
    if cache:
        env["WORKBUDDY_JUDGE_CACHE"] = str(Path(cache).resolve())
    payload = dict(record=record, deadline=deadline, task=task, sha=sha, settings=settings)
    process = ProcessRun()
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("Office deadline exceeded")
    try:
        await process.execute(
            [settings["python"], "-I", "-B", "-m", __name__],
            json.dumps(payload).encode(),
            cwd=root,
            env=env,
            timeout=timeout,
            output_limit=65536,
            fail_on_output_limit=True,
        )
    finally:
        journal = root / "usage.json"
        if journal.is_file():
            billed = strict_json(journal.read_text(encoding="utf-8"))
            validate_usage(billed)
            usage.update(billed)
    if process.process.returncode:
        raise AdapterError("Office rubric worker failed", fatal=True)
    return strict_json((root / "result.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
