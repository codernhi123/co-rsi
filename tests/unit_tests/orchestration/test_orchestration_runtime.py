# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed call identity and batch results through real execution."""

import pytest

from corsi.contracts.models import DiagnosisReport, OperatorContext, TrainTask
from corsi.kernel.dispatch.worker import ExecutionFailed, decode
from corsi.kernel.state.candidates import CandidateTree
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.unit_tests.kernel.runtime_scenarios import Operators, make_kernel


@pytest.mark.parametrize("explicit_stage", [None, "diagnose"])
def test_failure_stage_can_be_pinned_without_changing_another_active_call(tmp_path, explicit_stage):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    kernel.active_stage = "select"
    runtime.fail("attempt-0", "Controlled failure", stage=explicit_stage)
    expected = explicit_stage or "select"
    event = kernel.archive.get("attempt-0:terminal")["event"]
    assert event["stage"] == expected
    assert kernel.archive.get(f"attempt-0:{expected}:stage-failure")["event"]["stage"] == expected
    assert kernel.active_stage == "select"


def test_mutation_batch_isolates_workspaces_and_reuses_partial_results(tmp_path):
    from tests.unit_tests.kernel.runtime_scenarios import spec

    kernel, root = make_kernel(
        tmp_path,
        scheduling={"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}},
    )
    kernel.operators["optimize"] = dict(spec("SlotMutator", tmp_path / "ops.log"), module=__name__)
    runtime = OrchestrationRuntime(kernel)
    attempt = "attempt-0"
    runtime.start(attempt)
    slots = (0, 1, 2, 0)
    inputs = [
        dict(
            attempt=attempt,
            parent=root.snapshot_id,
            ctx=OperatorContext(call_id=attempt, config={"slot": slot}),
            history=(),
            diagnosis=DiagnosisReport(root.snapshot_id, "Improve"),
        )
        for slot in slots
    ]
    keys = [f"{attempt}:proposal-{index}" for index in range(len(inputs))]
    results = runtime.map(runtime.operators.optimize, inputs=inputs, keys=keys)
    assert [result.key for result in results] == keys
    assert [result.failed for result in results] == [False, True, False, False]
    for index in (0, 2, 3):
        snapshot = kernel.snapshots.load(results[index].value["snapshot_id"])
        assert snapshot.files["main.py"].content == (
            root.files["main.py"].content + f"# proposal {slots[index]}\n".encode()
        )
    assert results[0].value["snapshot_id"] == results[3].value["snapshot_id"]
    assert results[0].value["snapshot_id"] != results[2].value["snapshot_id"]

    starts = [kernel.journal.get(f"{key}:start:0") for key in keys]
    assert len({start["workspace"]["path"] for start in starts}) == len(keys)
    node = next(row for row in CandidateTree(kernel.archive).query() if row["attempt_id"] == attempt)
    assert node["call_schema_version"] == 1
    assert [call["step_id"] for call in node["calls"]] == keys
    assert [call["status"] for call in node["calls"]] == [
        "completed",
        "failed",
        "completed",
        "completed",
    ]
    assert [call["snapshot_id"] for call in node["calls"] if "snapshot_id" in call] == [
        results[index].value["snapshot_id"] for index in (0, 2, 3)
    ]

    reopened, _ = make_kernel(
        tmp_path,
        scheduling={"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}},
    )
    reopened.operators["optimize"] = kernel.operators["optimize"]
    runtime = OrchestrationRuntime(reopened)
    reused = runtime.map(runtime.operators.optimize, inputs=inputs, keys=keys)
    assert [result.key for result in reused] == keys
    assert [result.value for result in reused] == [result.value for result in results]
    assert [result.failed for result in reused] == [False, True, False, False]
    assert isinstance(reused[1].error, ExecutionFailed)
    assert str(reused[1].error) == str(results[1].error)
    assert (tmp_path / "ops.log").read_text().splitlines() == ["optimize"] * len(keys)


def test_repeated_rollout_calls_have_independent_evaluation_identity(tmp_path):
    kernel, root = make_kernel(
        tmp_path,
        scheduling={"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}},
    )
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    item = dict(
        attempt="attempt-0",
        parent=root.snapshot_id,
        ctx=OperatorContext(call_id="attempt-0"),
        cached=(),
        tasks=(TrainTask("train", "Observe"),),
    )
    keys = ["attempt-0:observation-a", "attempt-0:observation-b"]
    results = runtime.map(runtime.operators.rollout, inputs=[item, item], keys=keys)
    assert all(not result.failed and result.value["complete"] for result in results)
    recorded = kernel.archive.query(kind="evaluation_recorded")
    assert {row["event"]["evaluation_id"] for row in recorded} == {key + ":train" for key in keys}
    before = (tmp_path / "eval.log").read_bytes()
    runtime.map(runtime.operators.rollout, inputs=[item, item], keys=keys)
    assert (tmp_path / "eval.log").read_bytes() == before


def test_failed_rollout_retains_established_attempt_parent(tmp_path):
    kernel, root = make_kernel(tmp_path, mode="fail_rollout")
    runtime = OrchestrationRuntime(kernel)
    producer = "attempt-0"
    runtime.start(producer, parent=root.snapshot_id)
    mutation = runtime.call(
        runtime.operators.optimize,
        key=f"{producer}:optimize",
        stage_input=dict(
            attempt=producer,
            parent=root.snapshot_id,
            ctx=OperatorContext(call_id=producer),
            history=(),
            diagnosis=DiagnosisReport(root.snapshot_id, "Establish a non-root parent"),
        ),
    )
    parent = mutation["snapshot_id"]
    assert parent != root.snapshot_id
    assert runtime.snapshot(parent).parent_id == root.snapshot_id

    attempt = "attempt-1"
    key = f"{attempt}:rollout"
    runtime.start(attempt, parent=parent)
    with pytest.raises(ExecutionFailed, match="Unusable rollout plan") as failure:
        runtime.call(
            runtime.operators.rollout,
            key=key,
            stage_input=dict(
                attempt=attempt,
                parent=parent,
                ctx=OperatorContext(call_id=attempt),
                cached=(),
                tasks=(TrainTask("train", "Observe"),),
            ),
        )
    runtime.fail(attempt, str(failure.value))

    identity = kernel.journal.get(f"call:{key}:identity")
    assert identity["stage"] == "rollout"
    dispatched = decode(kernel.journal.get(f"{key}:start:0")["args"])
    assert dispatched[0].snapshot_id == decode(identity["input"])["parent"] == parent

    started = kernel.archive.get(f"{attempt}:start")["event"]
    assert started["parent"]["snapshot_id"] == parent
    terminal = kernel.archive.get(f"{attempt}:terminal")["event"]
    assert terminal["status"] == "failed"
    assert terminal["stage"] == "rollout"
    assert terminal["parent"]["snapshot_id"] == parent
    assert terminal["reason"] == str(failure.value)
    assert "candidate" not in terminal

    (node,) = CandidateTree(kernel.archive).query(status="failed")
    assert node["attempt_id"] == attempt
    assert node["parent_snapshot_id"] == parent
    assert node["parent_node_id"] == producer
    assert node["snapshot_id"] is None
    assert set(node["stages"]) == {"rollout"}
    assert node["reason"] == terminal["reason"]


def test_kernel_evaluate_ensemble_checks_members_and_scoped_runtime_qualifies(tmp_path):
    from corsi.contracts.models import FileState
    from corsi.orchestration.runtime import ScopedRuntime
    from corsi.substrate.storage.snapshot_store import build_snapshot

    kernel, root = make_kernel(tmp_path)
    scoped = ScopedRuntime(
        kernel_runtime := OrchestrationRuntime(kernel),
        stage_id="code",
        cycle_index=0,
        phase="harness",
        base_attempt=0,
        stage_max_attempts=2,
    )
    scoped.start("attempt-0", parent=root.snapshot_id)
    # Qualify hook keys under stage/cycle prefix.
    snap = kernel.snapshots.save(
        build_snapshot(
            {
                **root.files,
                "hook.py": FileState(b"def run(p): return {'ok': p['v']}\n"),
                "ens.py": FileState(b"def ensemble(p): return p['member_predictions'][0]['output']\n"),
            },
            parent=root,
        )
    )
    res = scoped.run_sandbox_hook("sel", snap.snapshot_id, "hook.py", {"v": 7})
    assert res == {"ok": 7}
    assert kernel.journal.get("hook:c0:code:sel:result") == {"value": {"ok": 7}}

    # Evaluate two baseline members and run ScopedRuntime.evaluate_ensemble + member mismatch check.
    r1 = kernel_runtime.evaluate("m1", root.snapshot_id, "val")
    r2 = kernel_runtime.evaluate("m2", snap.snapshot_id, "val")
    ens_report = scoped.evaluate_ensemble("ens", snap.snapshot_id, [r1["evaluation_id"]], "val", entrypoint="ens.py")
    assert ens_report["evaluation_id"] == "c0:code:ens"
    with pytest.raises(ValueError, match="identity differs"):
        scoped.evaluate_ensemble(
            "ens", snap.snapshot_id, [r1["evaluation_id"], r2["evaluation_id"]], "val", entrypoint="ens.py"
        )


class SlotMutator(Operators):
    def optimize(self, candidate, diagnosis, ctx):
        self.record("optimize")
        if ctx.config["slot"] == 1:
            raise ValueError("Second proposal failed")
        candidate.write_bytes(
            "main.py",
            candidate.read_bytes("main.py") + f"# proposal {ctx.config['slot']}\n".encode(),
        )


def test_submit_evaluation_returns_call_result_on_business_failure_and_forwards_search_l2(tmp_path):
    from corsi.contracts.validation import InvalidEvaluationResult

    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)

    def failing_steps(*_args, **_kwargs):
        raise InvalidEvaluationResult("broken eval")
        yield  # pragma: no cover

    kernel.submitted_evaluation_steps = failing_steps
    handle = runtime.submit_evaluation("eval-fail", root.snapshot_id, "val")
    finished = runtime.wait_any((handle,))
    outcome = finished.result()
    assert outcome.failed
    assert isinstance(outcome.error, InvalidEvaluationResult)

    stream = runtime.search("l2-opts", [], window_size=3, max_staleness=1)
    assert stream.window_size == 3
    assert stream.max_staleness == 1
    kernel.close()
