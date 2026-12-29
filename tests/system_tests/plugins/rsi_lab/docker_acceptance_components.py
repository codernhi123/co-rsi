# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Small deterministic components for real Lab/Docker acceptance.

The acceptance setup copies this module into an isolated library and registers
its orchestration entry there. Production registries are never modified.
"""

import asyncio
import os
import signal
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from corsi.contracts.benchmark import Task, metric, prepared_benchmark
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, OpSpec
from corsi.substrate.configuration import fields
from corsi.substrate.telemetry.runtime_logging import emit


def normalize_config(config):
    return fields(config, dict(directory="/work/controls", serial=False))


def prepare(config, **requirements):
    return normalize_config(config), {}, False


def interrupt_coordinator(signum, frame):
    # Let the real framework close parent-death pipes and collect termination
    # evidence. This is a test fault, not a synthetic finished.json.
    raise InterruptedError("Controlled Lab coordinator interruption")


class Orchestrator:
    def run(self, ctx):
        runtime = ctx.runtime
        runtime.evaluate("baseline", ctx.root, "val")
        runtime.start("attempt-0")
        report = runtime.evaluate("train-input", ctx.root, "train", "attempt-0")
        specs = [
            OpSpec(
                key=marker,
                operator=runtime.operator_spec("diagnose"),
                request=DiagnoseInput(parent=runtime.view(ctx.root), rollout=report),
                target_snapshot_id=ctx.root,
                slot="diagnose",
                role="diagnose",
                config_override=dict(marker=marker, directory=ctx.config["directory"]),
            )
            for marker in ("A", "B")
        ]
        directory = Path(ctx.config["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "coordinator.pid").write_text(str(os.getpid()))
        previous = signal.signal(signal.SIGUSR1, interrupt_coordinator)
        try:
            result = runtime.map_ops(
                "lab-concurrent",
                specs,
                max_concurrency=1 if ctx.config["serial"] else 2,
            )
        finally:
            signal.signal(signal.SIGUSR1, previous)
        if any(item.failed for item in result):
            raise RuntimeError("Acceptance call failed")
        runtime.finish_attempt("attempt-0", "no_change", "Acceptance only observes calls", parent=ctx.root)
        return runtime.finish_selected("attempt_limit", [ctx.root], ctx.root)


class Diagnose:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def diagnose(self, parent, rollout, ctx):
        directory = Path(ctx.config["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        marker = ctx.config["marker"]
        # Concurrent appends can overwrite one another on a Docker Desktop bind mount.
        (directory / f"invocation-{uuid4().hex}").write_text(marker, encoding="utf-8")
        emit("worker_ready", message=f"Acceptance {marker}")
        (directory / f"started-{marker}").touch()
        until = time.monotonic() + 180
        while marker == "B" and not (directory / "release-B").exists():
            if time.monotonic() > until:
                raise TimeoutError("Acceptance B was not released")
            time.sleep(0.05)
        reply = asyncio.run(ctx.llm.invoke(messages=[dict(role="user", content=f"Reply OK {marker}")]))
        return DiagnosisReport(parent.snapshot_id, reply.content)

    def run(self, request, ctx):
        return self.diagnose(request.parent, request.rollout, ctx)


class Usage:
    @staticmethod
    def model_dump(**kwargs):
        return dict(input_tokens=20, output_tokens=10)


class OfflineModel:
    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    async def invoke(self, *, messages):
        return SimpleNamespace(content="OK", usage_metadata=Usage(), response_model="offline-lab")


class Target:
    metering = "external"
    retry_safe = True
    execution_timeout = 5

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls()

    def execute(self, snapshot_id, task, *, timeout):
        return dict(
            status="completed",
            output=1,
            elapsed=0.01,
            token_usage=dict(usage=dict(input_tokens=3, output_tokens=2), provider="test", model="offline-lab"),
        )


class Benchmark:
    grader_id, runtime_id = "lab-grader", "lab-runtime"
    metrics = {"score": metric("Score", "Result of the fixture", unit="count", failure_score=0, format="number")}
    grading_timeout = 5
    retry_safe = True

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def prepare(cls, config, context):
        return prepared_benchmark(
            tasks=[Task(split, split, split, {"input": split}) for split in ("train", "val", "test")],
            public_artifacts=[],
            private_artifacts=[],
            grader_id=cls.grader_id,
            runtime_id=cls.runtime_id,
            metrics=cls.metrics,
            execution={},
            grading={},
        )

    @classmethod
    def create(cls, prepared, context):
        return cls()

    def grade(self, task, result, *, timeout):
        return dict(scores={"score": result["payload"]}, artifacts=[])
