# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated kernel stage usage, experience commit recovery, GEPA audit budget, and hotfix binding contracts."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.contracts.benchmark import Task
from corsi.contracts.models import FileState, ScopeSpec, Stage
from corsi.kernel.runtime import Kernel
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.benchmark import evaluation_prepared
from tests.unit_tests.kernel.runtime_scenarios import Benchmark as BaseBenchmark
from tests.unit_tests.kernel.runtime_scenarios import Operators as BaseOperators
from tests.unit_tests.orchestration.common.experience.history_pipeline import make


@pytest.mark.skipif(os.name != "posix", reason="Kernel imports require POSIX")
def test_external_usage_keeps_diagnose_and_optimize_stages(tmp_path, monkeypatch):
    from corsi.kernel.dispatch import worker_model

    for name, method in (("planning", "diagnose"), ("coding", "optimize"), ("legacy", None)):
        directory = tmp_path / name
        (directory / "artifacts").mkdir(parents=True)
        request = dict(execution_id=name)
        if method:
            request["method"] = method
        (directory / "request.json").write_text(json.dumps(request))
        (directory / "artifacts/agentic-usage.json").write_text(
            json.dumps(
                dict(
                    backend="workswarm",
                    model="default",
                    attempt_id="attempt",
                    parent_snapshot="parent",
                )
            )
        )
    records = {}
    monkeypatch.setattr(worker_model, "UsageRecorder", lambda archive: None)
    meter = SimpleNamespace(record=lambda call_id, ctx, *args, **kwargs: records.setdefault(call_id, ctx.stage))
    worker_model.collect_usage(SimpleNamespace(directory=tmp_path), SimpleNamespace(run_id="run"), meter)
    assert records == {
        "planning:external-agent": "diagnose",
        "coding:external-agent": "optimize",
        "legacy:external-agent": "optimize",
    }


@pytest.mark.skipif(os.name != "posix", reason="Managed Kernel requires POSIX")
@pytest.mark.parametrize("boundary", ["experience:before", "experience:committed"])
def test_terminal_experience_recovery_at_commit_boundaries(tmp_path, boundary):
    from corsi.kernel.state.experience import recover_history

    kernel, root = make(tmp_path, "model")
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    kernel.record_terminal("attempt-0", "no_change", "No diff", parent=root.snapshot_id)

    def crash(point):
        if point == boundary:
            raise RuntimeError("injected crash")

    kernel.checkpoint = crash
    with pytest.raises(RuntimeError, match="injected crash"):
        recover_history(kernel)

    def continue_at_checkpoint(_):
        return None

    kernel.checkpoint = continue_at_checkpoint
    recover_history(kernel)
    recover_history(kernel)
    assert len(kernel.archive.query(kind="experience_recorded")) == 1
    assert len((tmp_path / "summary-model.jsonl").read_text().splitlines()) == 1
    rows = (kernel.archive.directory / "experience/history.jsonl").read_text().splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["evaluations"] == []


class Operators(BaseOperators):
    def __init__(self, log, optimization_object=None):
        super().__init__(log)


class Target:
    metering = "none"
    execution_timeout = 5

    def execute(self, snapshot_id, task, *, timeout):
        return dict(output=0.5, elapsed=0.01, status="completed")


class Benchmark(BaseBenchmark):
    def grade(self, task, output, *, timeout):
        # Imperfect scores exercise every epoch batch, independent of model luck.
        return dict(scores=dict(score=output["payload"]), artifacts=[])


def local_evaluation(self, stage, task, output, snapshot_id, timeout, execution_id, **kwargs):
    """Substitute only local Target/grader calls; persist real evaluator facts."""
    self.last_execution = None
    return (
        self.target.execute(snapshot_id, task, timeout=timeout)
        if stage == "execute"
        else self.benchmark.grade(task, output, timeout=timeout)
    )


def make_kernel(directory, *, use="population"):
    directory = Path(directory)
    store = SnapshotStore(directory, FileRules(lambda _: True, "all"))
    root = store.save(build_snapshot({"main.py": FileState(b"pass\n")}))
    archive = Archive(directory / "run", "run", snapshots={"run": store})

    def spec(name, **config):
        return dict(module=__name__, name=name, config=config, retry_safe=True)

    operators = {stage.value: spec("Operators", log=str(directory / "ops.log")) for stage in Stage}
    operators["optimize"]["config"]["optimization_object"] = dict(kind="instruction", paths=["main.py"])
    operators["rollout"] = dict(
        module="corsi.algorithm.gepa.operators.rollout.gepa_minibatch_sampler",
        name="GEPAMinibatchSampler",
        config={},
        retry_safe=True,
    )
    tasks = tuple(
        Task(f"{split}-{i}", f"{split}-{i}", split, dict(input=i))
        for split, count in (("train", 100), ("val", 50), ("test", 300))
        for i in range(count)
    )
    kernel = Kernel(
        archive,
        store,
        operators,
        spec("Target"),
        dict(
            spec("Benchmark", log=str(directory / "eval.log")),
            prepared=evaluation_prepared(Benchmark, tasks),
            runtime=dict(directory=str(archive.directory), run_id="run", root_id=root.snapshot_id),
        ),
        tasks,
        scope=ScopeSpec(("main.py",)),
        implementation_id="gepa-audit-budget-v1",
        primary_metric="score",
        max_attempts=34,
        orchestrator=dict(use=use, config=dict(num_epochs=1, reflection_minibatch_size=3)),
    )
    return kernel, root


def test_population_freezes_its_derived_algorithm_threshold(tmp_path):
    kernel, _ = make_kernel(tmp_path, use="population")
    assert kernel.config["effective_max_metric_calls"] == 1954
    assert "flashrsi_gepa" not in kernel.config


def test_builtin_persistent_paths_are_isolated_without_changing_old_binding(tmp_path):
    from corsi.kernel.hotfix import state_binding

    original = dict(
        module="corsi.orchestration.operator.optimize.agentic_mutator",
        name="AgenticMutator",
        config=dict(
            session=dict(enabled=True, directory="old-session", scope_id="original", model="model")
        ),
    )
    revised = state_binding(original, tmp_path / "optimize" / "2", 2)
    assert original["config"]["session"]["directory"] == "old-session"
    assert revised["config"]["session"]["directory"] != "old-session"
    assert revised["config"]["session"]["scope_id"] != "original"
    assert state_binding(original, tmp_path, 0) == original
    unrelated = dict(
        module="tests.support.hotfix_components",
        name="RememberingOptimize",
        config=dict(session={"directory": "custom"}, history_directory="custom-history"),
    )
    assert state_binding(unrelated, tmp_path, 2) == unrelated
