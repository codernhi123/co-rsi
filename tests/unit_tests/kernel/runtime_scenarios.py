# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Importable operators for real subprocess lifecycle acceptance."""

import os
import subprocess
import sys
import time
from pathlib import Path

from corsi.contracts.benchmark import Task
from corsi.contracts.models import (
    Decision,
    DiagnosisReport,
    FileState,
    RolloutPlan,
    ScopeSpec,
    Selection,
    Stage,
)
from corsi.kernel.dispatch.worker import RecoverableExecutionError
from corsi.kernel.runtime import Kernel
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.benchmark import evaluation_prepared


class Operators:
    def __init__(self, log, mode="normal"):
        self.log, self.mode = Path(log), mode

    def record(self, stage):
        with self.log.open("a") as stream:
            stream.write(stage + "\n")
        if self.mode == "retry" and stage == "diagnose":
            raise RecoverableExecutionError("temporary failure")

    def select(self, versions, history, ctx):
        self.record("select")
        return Selection(versions[-1].snapshot_id)

    def plan_rollout(self, parent, tasks, cached, ctx):
        self.record("rollout")
        if self.mode == "fail_rollout":
            raise ValueError("Unusable rollout plan")
        if self.mode == "reuse" and cached:
            return RolloutPlan(cached[0].task_ids, cached[0].result_id)
        return RolloutPlan(tuple(t.task_id for t in tasks))

    def diagnose(self, parent, rollout, ctx):
        self.record("diagnose")
        return DiagnosisReport(parent.snapshot_id, "Improve source")

    def optimize(self, candidate, diagnosis, ctx):
        self.record("optimize")
        if self.mode == "no_change":
            return
        if self.mode == "scope":
            candidate.write_bytes("hidden.txt", b"violation")
            return
        if self.mode == "interrupt_optimize" and self.log.read_text().count("optimize") == 1:
            candidate.write_bytes("main.py", b"partial")
            Path(str(self.log) + ".ready").touch()
            time.sleep(60)
        if not (candidate.read_bytes("main.py") != b"partial"):
            raise AssertionError
        candidate.write_bytes("main.py", candidate.read_bytes("main.py") + b"# improved\n")

    def check(self, parent, candidate, diff, rollout, ctx):
        self.record("filter")
        return Decision(self.mode not in ("reject", "reuse"), "checked")

    def decide(self, candidate, parent, ctx):
        self.record("gate")
        for report in (candidate, parent):
            if "items" not in report:
                raise AssertionError
            if not (all(set(item) == {"task_id", "repetition", "status", "scores"} for item in report["items"])):
                raise AssertionError
            if not ("artifacts" not in report and "output" not in report):
                raise AssertionError
        return Decision(True, "accepted")

    def background(self, *, delay=60):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.log.write_text(f"{os.getpid()} {child.pid}")
        time.sleep(delay)
        return "done"

    def run(self, request, ctx):
        from corsi.contracts.models import (
            DiagnoseInput,
            FilterInput,
            GateInput,
            RolloutInput,
            SelectInput,
            VersionSummary,
        )

        if isinstance(request, SelectInput):
            return self.select(request.versions, request.history, ctx)
        if isinstance(request, RolloutInput):
            return self.plan_rollout(
                VersionSummary(request.parent_id), request.tasks, request.cached_results, ctx
            )
        if isinstance(request, DiagnoseInput):
            return self.diagnose(request.parent, request.rollout, ctx)
        if isinstance(request, FilterInput):
            return self.check(request.parent, request.candidate, request.diff, request.rollout, ctx)
        if isinstance(request, GateInput):
            return self.decide(request.candidate_val, request.parent_val, ctx)
        raise TypeError(f"Unsupported request type: {type(request).__name__}")

    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import EditReceipt

        self.optimize(workspace, request, ctx)
        return EditReceipt(changed_paths=())


class Target:
    metering = "external"
    execution_timeout = 5

    def __init__(self, log):
        self.log = Path(log)

    def execute(self, snapshot_id, task, *, timeout):
        with self.log.open("a") as stream:
            stream.write(f"execute:{task.task_id}\n")
        return dict(
            output=task.public_input,
            elapsed=0.01,
            status="completed",
            token_usage=dict(usage={"input_tokens": 3, "output_tokens": 2}, provider="test", model="test"),
        )


class Benchmark:
    grading_timeout = 5
    grader_id = "grader-v1"
    runtime_id = "runtime-v1"
    metrics = {
        "score": {
            "unit": "fraction",
            "direction": "maximize",
            "aggregation": "mean",
            "zero_is_failure": True,
        }
    }
    failure_scores = None

    def __init__(self, log):
        self.log = Path(log)

    @classmethod
    def create(cls, prepared, context):
        return cls(**context.config)

    def grade(self, task, output, *, timeout):
        with self.log.open("a") as stream:
            stream.write(f"grade:{task.task_id}\n")
        return dict(scores={"score": 1}, artifacts=[])


def spec(name, log, **config):
    return dict(
        module="tests.unit_tests.kernel.runtime_scenarios",
        name=name,
        config=dict(log=str(log), **config),
        retry_safe=True,
    )


def make_kernel(
    directory,
    *,
    crash=None,
    mode="normal",
    eval_crash=None,
    token_limit=None,
    root_path="main.py",
    **options,
):
    directory = Path(directory)
    store = SnapshotStore(directory, FileRules(lambda _: True, "all"))
    root = store.save(build_snapshot({root_path: FileState(b"pass\n")}))
    archive = Archive(directory / "run", "run", snapshots={"run": store})

    write = archive.write_json_artifact

    def save(path, fact):
        result = write(path, fact)
        if eval_crash is not None and fact.get("kind") == eval_crash:
            os._exit(78)
        return result

    archive.write_json_artifact = save

    def checkpoint(point):
        if point == crash:
            os._exit(77)

    from corsi.substrate.metering.llm_meter import UsageMeter, UsageRecorder

    meter = None if token_limit is None else UsageMeter("run", UsageRecorder(archive), token_limit=token_limit)
    tasks = tuple(Task(split, split, split, {"input": split}) for split in ("train", "val", "test"))
    operators = {stage.value: spec("Operators", directory / "ops.log", mode=mode) for stage in Stage}

    kernel = Kernel(
        archive,
        store,
        operators,
        spec("Target", directory / "eval.log"),
        dict(
            spec("Benchmark", directory / "eval.log"),
            prepared=evaluation_prepared(Benchmark, tasks),
            runtime=dict(directory=str(archive.directory), run_id="run", root_id=root.snapshot_id),
        ),
        tasks,
        meter=meter,
        scope=ScopeSpec((root_path,)),
        implementation_id="test-v1",
        checkpoint=options.pop("checkpoint", checkpoint),
        **options,
    )
    return kernel, root


if __name__ == "__main__":
    import json

    kernel, root = make_kernel(sys.argv[1], **json.loads(sys.argv[2]))
    sys.stdout.write(json.dumps(kernel.run(root)) + "\n")  # noqa: TID251 -- subprocess JSON result
