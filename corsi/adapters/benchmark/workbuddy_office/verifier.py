# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run Office scripts in the disposable sandbox; only the child imports the plugin."""

import asyncio
import math
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.judge.client import empty_usage
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.sandbox.payload import pack_directory_paths, safe_extract_tar

from . import rule, worker


class VerificationError(RuntimeError):
    def __init__(self, message, evidence):
        super().__init__(message)
        self.evidence = evidence


async def _run_rule(backend, sandbox, task, root, deadline, evidence):
    command, env = rule.command(task)
    variables = [f"{k}={v}" for k, v in env.items() if not k.startswith("WORKBUDDY_VERIFIER_")]
    await backend.copy_in(sandbox, pack_directory_paths(task, ["tests"]), "/")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Office deadline exceeded")
    result = await backend.exec(
        sandbox, ["env", *variables, "bash", "-c", command], command_id="office-rules", timeout_sec=remaining
    )
    evidence.update(exit_code=result.exit_code, timed_out=result.timed_out, stderr=result.stderr[-2048:])
    if result.timed_out or result.exit_code not in (0, 2):
        raise ValueError("Office rule command failed")
    raw, meta = await backend.copy_out(sandbox, ["/logs/verifier"])
    if meta.get("rejected"):
        raise ValueError("Incomplete verifier logs")
    output = root / "output"
    safe_extract_tar(raw, output)
    logs = output / "logs/verifier"
    record = rule.receipt(logs)
    if result.exit_code == 2 and not rule.confirmed_missing(logs, task):
        raise ValueError("Unconfirmed Office extraction failure")
    evidence.update(rule=record, missing=result.exit_code == 2)
    return record, logs


async def _score(backend, sandbox, task, root, deadline, settings, evidence):
    record, logs = await _run_rule(backend, sandbox, task, root, deadline, evidence)
    reward = record["reward"]
    judge_score = None
    if settings and evidence["missing"]:
        reward = judge_score = 0.0
    elif settings:
        shutil.copytree(task / "tests", root / "tests")
        shutil.copyfile(task / "instruction.md", root / "instruction.md")
        # Tar headers contain filesystem timestamps, not scoring inputs.
        private = encode(
            {
                path.relative_to(task).as_posix(): digest(path.read_bytes())
                for path in sorted((task / "tests").rglob("*"))
                if path.is_file()
            }
        )
        shutil.move(logs.parent, root / "logs")
        shutil.copytree(task.parents[1] / "shared/verifier", root / "plugin/shared/verifier")
        report = await worker.judge(
            root, record, deadline, task=task.name, sha=digest(private), settings=settings, usage=evidence["usage"]
        )
        evidence["rubric"] = report
        reward, judge_score = report["overall"], report["rubric"]
    return dict(
        score=reward,
        rules_score=record["reward"],
        judge_score=judge_score,
        evidence=evidence,
        usage=evidence.get("usage", {}),
    )


async def verify(backend, sandbox, task_dir, *, scoring, judge_model, timeout):
    evidence = dict(task=task_dir.name, scoring=scoring)
    try:
        if scoring not in ("rules", "composite") or (scoring == "rules") != (judge_model is None):
            raise ValueError("Invalid Office judge settings")
        if scoring == "composite":
            if not isinstance(judge_model, dict) or not judge_model.get("config"):
                raise ValueError("Expected prepared judge_model")
            evidence["usage"] = empty_usage()
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected positive Office timeout")
        deadline = time.monotonic() + timeout
        with TemporaryDirectory(prefix="office-judge-") as root:
            run = _score(backend, sandbox, task_dir, Path(root), deadline, judge_model, evidence)
            return await asyncio.wait_for(run, timeout)
    except ExecutionUncertain:
        raise
    except Exception as exc:
        evidence["error"] = type(exc).__name__
        raise VerificationError("Office verification failed", evidence) from exc
