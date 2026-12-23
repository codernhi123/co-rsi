# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interrupt the run owner while real supervised search work is in flight."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from corsi.contracts.interfaces import DiagnoseContext
from corsi.contracts.models import DiagnosisReport, OperatorContext, Selection, VersionSummary
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.orchestration.runtime import BoundOperator, OrchestrationRuntime
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.unit_tests.kernel.runtime_scenarios import Target, make_kernel

pytestmark = pytest.mark.replay_e2e

MODULE = "tests.system_tests.kernel.recovery.test_search_decisions"
PREFIX = "search:run:4:tree"


def wait_for(path, timeout=10):
    end = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= end:
            raise TimeoutError(path)
        time.sleep(0.01)


class SearchSelect:
    def select(self, versions, history, ctx):
        directory = Path(ctx.config["directory"])
        child = ctx.config["child"]
        with (directory / "selections").open("a") as stream:
            stream.write(child + "\n")
        (directory / f"{child}-started").touch()
        if child == "A":
            wait_for(directory / "B-started")
        if child == "C":
            wait_for(directory / "release-C")
        return Selection(versions[0].snapshot_id)


class LateTarget(Target):
    # This execution waits across A's dispatch and a separate decision model process.
    execution_timeout = 20

    @contextmanager
    def bind_snapshot(self, snapshot_id, split):
        with (self.log.parent / "bindings").open("a") as stream:
            stream.write(f"{split}\n")
        yield

    def execute(self, snapshot_id, task, *, timeout):
        (self.log.parent / "B-started").touch()
        wait_for(self.log.parent / "release-B")
        if (self.log.parent / "pause-B-exit").exists():
            # Keep the Worker alive after execute has returned and published its receipt.
            threading.Thread(target=time.sleep, args=(60,), daemon=False).start()
        return super().execute(snapshot_id, task, timeout=timeout)


class DecisionWorker:
    def diagnose(self, parent, rollout, ctx):
        reply = asyncio.run(ctx.model.invoke(messages=[dict(role="user", content="Choose C")]))
        return DiagnosisReport(parent.snapshot_id, reply.content)


def make_search_kernel(directory, fault):
    def checkpoint(label):
        if fault == "committed" and label == "search:decision-committed":
            os._exit(82)

    model = dict(
        client=dict(
            module="tests.support.operator_pipeline",
            name="OfflineModel",
            config=dict(log=str(directory / "model"), response="C"),
        ),
        provider="test",
        model_name="offline",
    )
    kernel, root = make_kernel(
        directory,
        model=model,
        stage_timeout=35,
        checkpoint=checkpoint,
        scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=3))),
    )
    specs = dict(
        select=dict(module=MODULE, name="SearchSelect", retry_safe=True),
        diagnose=dict(module=MODULE, name="DecisionWorker"),
    )
    kernel.operators.update(specs)
    kernel.config["operators"].update(specs)
    kernel.target = dict(kernel.target, module=MODULE, name="LateTarget")
    kernel.orchestrator = DecisionScenario(directory, fault)
    return kernel, root


class DecisionScenario:
    def __init__(self, directory, fault):
        self.directory = directory
        self.fault = fault

    def recover(self, runtime, root):
        return True

    def run(self, runtime, root):
        runtime.start("attempt-0")

        def request(key):
            return dict(
                kind="call",
                key=key,
                operator="select",
                stage_input=dict(
                    attempt="attempt-0",
                    versions=(VersionSummary(root),),
                    history=(),
                    ctx=OperatorContext(
                        call_id="attempt-0",
                        config=dict(directory=str(self.directory), child=key),
                    ),
                ),
            )

        search = runtime.search(
            "tree",
            [
                request("A"),
                dict(kind="evaluation", key="B", snapshot_id=root, split="train"),
            ],
        )
        if search.index == 0:
            assert [row.key for row in search.wait_completed()] == ["A"]
            operator = BoundOperator(
                "diagnose",
                lambda item: (
                    item["attempt"],
                    [VersionSummary(root), {}, DiagnoseContext(call_id=item["attempt"])],
                    None,
                ),
                lambda value, item: value,
            )
            advice = search.call_for_decision("choose", operator, stage_input=dict(attempt="attempt-0"))
            # Give B a completed worker receipt while its scheduler has not yet
            # consumed the result, then retire it in the same commit as C.
            (self.directory / "release-B").touch()
            kernel = runtime._kernel
            records = EvaluationRecorder(kernel.archive).load(search.managed_key("B"))
            started = next(fact for fact in records if fact["kind"] == "call_started")
            token = hashlib.sha256(started["execution_id"].encode()).hexdigest()
            execution = kernel.executor.directory / token
            finished = execution / "finished.json"
            result_file = execution / "result.json"
            if self.fault == "cancel-receipt":
                wait_for(result_file)
                assert not finished.exists()
            else:
                wait_for(finished)
                receipt = json.loads(finished.read_text())
                assert receipt["status"] == "completed", receipt
            result = json.loads(result_file.read_text())
            assert result["status"] == "completed", result
            assert decode(result["value"])["token_usage"]["usage"] == {
                "input_tokens": 3,
                "output_tokens": 2,
            }
            if self.fault == "calculating":
                os._exit(81)
            search.commit(
                state=dict(tree=["A"], rng=(3, 8)),
                successors=[request(advice.summary)],
                cancel=["B"],
            )
        if search.index == 1:
            assert search.pending == ("C",)
            assert [row.key for row in search.wait_completed()] == ["C"]
            search.commit(state=dict(tree=[*search.state["tree"], "C"], rng=search.state["rng"]))
        assert search.state == dict(tree=["A", "C"], rng=(3, 8))
        search.drain_cancelled()
        return runtime.finish_selected("search_done", [], None)


@pytest.mark.parametrize("fault", ["calculating", "committed", "started"])
def test_search_restarts_at_the_committed_decision_boundary(tmp_path, fault):
    args = [sys.executable, "-m", MODULE, str(tmp_path)]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    if fault == "started":
        with subprocess.Popen(
            [*args, fault], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as process:
            try:
                wait_for(tmp_path / "C-started", timeout=25)
                assert process.poll() is None
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)
        assert process.returncode < 0
    else:
        result = subprocess.run([*args, fault], env=env, capture_output=True, text=True, timeout=25)
        assert result.returncode == {"calculating": 81, "committed": 82}[fault], result.stderr

    kernel, _ = make_search_kernel(tmp_path, "resume")
    assert kernel.journal.get(f"{PREFIX}:delivery:0") == {"completed": ["A"]}
    decisions = kernel.scheduling_ledger.load_decisions(PREFIX)
    assert (len(decisions) == 1) == (fault != "calculating")
    assert kernel.journal.get(f"{PREFIX}:decision:0") is None
    assert kernel.journal.get(f"call:{PREFIX}:work:1:C:terminal") is None
    assert (tmp_path / "C-started").exists() == (fault == "started")

    (tmp_path / "release-C").touch()
    result = subprocess.run([*args, "resume"], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["reason"] == "search_done"
    recovered, _ = make_search_kernel(tmp_path, "resume")
    decisions = recovered.scheduling_ledger.load_decisions(PREFIX)
    assert len(decisions) == 2
    decision, final = decisions
    assert decision["consumed"] == ["A"] and decision["cancelled"] == ["B"]
    assert [request["key"] for request in decode(decision["successors"])] == ["C"]
    assert final["consumed"] == ["C"]
    assert decode(final["state"]) == dict(tree=["A", "C"], rng=(3, 8))
    assert recovered.journal.get(f"{PREFIX}:decision:0") is None
    assert recovered.archive.get(f"search_decision:{PREFIX}:0") is not None
    calls = (tmp_path / "selections").read_text().splitlines()
    assert calls == ["A", "C"] + (["C"] if fault == "started" else [])
    assert len((tmp_path / "model").read_text().splitlines()) == 1
    assert (tmp_path / "eval.log").read_text().splitlines() == ["execute:train"]
    if fault != "calculating":
        assert (tmp_path / "bindings").read_text().splitlines() == ["train"]
    usage = UsageRecorder(recovered.archive).facts()
    (model_usage,) = [fact for fact in usage if fact["context"]["purpose"] == "worker_usage"]
    (late_usage,) = [fact for fact in usage if fact["context"].get("evaluation_id") == f"{PREFIX}:work:1:B"]
    assert model_usage["usage"]["known_tokens"] == 30
    assert late_usage["usage"]["known_tokens"] == 5
    c_key = f"{PREFIX}:work:1:C"
    c_start = recovered.journal.get(f"{c_key}:start:0")
    assert c_start["execution_id"] == f"run:{c_key}:0"
    if fault == "started":
        cancelled = recovered.journal.get(f"{c_key}:execution:0")
        assert cancelled["execution"]["termination_reason"] == "scheduler_exited"
        token = hashlib.sha256(c_start["execution_id"].encode()).hexdigest()
        proof = json.loads((recovered.executor.directory / token / "finished.json").read_text())["termination"]
        assert proof["confirmed"] and not proof["residual"]
        assert recovered.journal.get(f"{c_key}:start:1")["execution_id"] == f"run:{c_key}:1"
    else:
        assert recovered.journal.get(f"{c_key}:start:1") is None
    assert recovered.journal.get(f"call:{PREFIX}:compute:0:6:choose:terminal")["status"] == "completed"
    assert recovered.journal.get(f"call:{PREFIX}:work:1:C:terminal")["status"] == "completed"
    assert recovered.journal.get(f"{PREFIX}:decision:2") is None


def test_cancelled_execution_settles_published_usage_without_expanding(tmp_path):
    (tmp_path / "pause-B-exit").touch()
    (tmp_path / "release-C").touch()
    kernel, root = make_search_kernel(tmp_path, "cancel-receipt")
    assert kernel.run(root)["reason"] == "search_done"

    evaluation_id = f"{PREFIX}:work:1:B"
    records = EvaluationRecorder(kernel.archive).load(evaluation_id)
    (call,) = [row["call"] for row in records if row["kind"] == "call"]
    assert call["stage"] == "execute"
    assert call["execution"]["termination_reason"] == "cancelled"
    (usage,) = [
        row for row in UsageRecorder(kernel.archive).facts() if row["context"].get("evaluation_id") == evaluation_id
    ]
    assert usage["usage"]["known_tokens"] == 5
    decisions = kernel.scheduling_ledger.load_decisions(PREFIX)
    assert len(decisions) == 2
    assert decisions[0]["cancelled"] == ["B"]
    assert kernel.journal.get(f"{PREFIX}:delivery:1") == {"completed": ["C"]}
    assert kernel.journal.get(f"{PREFIX}:decision:0") is None


def test_delivers_multiple_completed_keys_in_observed_order_and_replays(tmp_path):
    kernel, root = make_search_kernel(tmp_path, "resume")
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    (tmp_path / "B-started").touch()

    def request(key):
        return dict(
            kind="call",
            key=key,
            operator="select",
            stage_input=dict(
                attempt="attempt-0",
                versions=(VersionSummary(root.snapshot_id),),
                history=(),
                ctx=OperatorContext(
                    call_id="attempt-0",
                    config=dict(directory=str(tmp_path), child=key),
                ),
            ),
        )

    # C is first in the request order, but A returns before C is released.
    initial = [request("C"), request("A")]
    search = runtime.search("order", initial)
    runtime.wait_any((search._pending["A"],))
    (tmp_path / "release-C").touch()
    runtime.wait_any((search._pending["C"],))
    assert [row.key for row in search.wait_completed()] == ["A", "C"]

    rebuilt, _ = make_search_kernel(tmp_path, "resume")
    search = OrchestrationRuntime(rebuilt).search("order", initial)
    assert [row.key for row in search.wait_completed()] == ["A", "C"]
    assert (tmp_path / "selections").read_text().splitlines().count("A") == 1
    assert (tmp_path / "selections").read_text().splitlines().count("C") == 1

    # This logical key resembles an execution fact of A, but cannot alias it.
    search.commit(state={}, successors=[request("A:start:0")])
    assert [row.key for row in search.wait_completed()] == ["A:start:0"]
    search.commit(state={"done": True})
    assert not search.pending


if __name__ == "__main__":
    kernel, root = make_search_kernel(Path(sys.argv[1]), sys.argv[2])
    # After an owner SIGKILL the supervisor may still be publishing its proof.
    from corsi.kernel.dispatch.worker import ExecutionUncertain

    deadline = time.monotonic() + 10
    while True:
        try:
            final = kernel.run(root)
            break
        except ExecutionUncertain:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    print(json.dumps(final))
