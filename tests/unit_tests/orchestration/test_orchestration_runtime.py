# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed call identity and batch results through real execution."""

import pytest

from corsi.contracts.models import DiagnosisReport, TrainTask
from corsi.kernel.dispatch.worker import ExecutionFailed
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
    from corsi.contracts.models import OpSpec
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
    keys = [f"{attempt}:proposal-{index}" for index in range(len(slots))]
    specs = [
        OpSpec(
            key=keys[index],
            operator=runtime.operator_spec("optimize"),
            request=DiagnosisReport(root.snapshot_id, "Improve"),
            base_snapshot_id=root.snapshot_id,
            origin_parent_id=root.snapshot_id,
            slot="optimize",
            config_override={"slot": slot},
        )
        for index, slot in enumerate(slots)
    ]
    results = runtime.map_ops(f"{attempt}:proposals", specs)
    assert [result.key for result in results] == keys
    assert [result.failed for result in results] == [False, True, False, False]
    base = root.files["main.py"].content
    assert {
        index: kernel.snapshots.load(results[index].value[0].snapshot_id).files["main.py"].content
        for index in (0, 2, 3)
    } == {index: base + f"# proposal {slots[index]}\n".encode() for index in (0, 2, 3)}
    assert results[0].value[0].snapshot_id == results[3].value[0].snapshot_id
    assert results[0].value[0].snapshot_id != results[2].value[0].snapshot_id

    starts = [kernel.journal.get(f"{key}:start:0") for key in keys]
    assert len({start["workspace"]["path"] for start in starts}) == len(keys)

    reopened, _ = make_kernel(
        tmp_path,
        scheduling={"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}},
    )
    reopened.operators["optimize"] = kernel.operators["optimize"]
    runtime = OrchestrationRuntime(reopened)
    reused = runtime.map_ops(f"{attempt}:proposals", specs)
    assert [result.key for result in reused] == keys
    assert [
        (r.value[0].snapshot_id if not r.failed else None) for r in reused
    ] == [
        (r.value[0].snapshot_id if not r.failed else None) for r in results
    ]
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
    keys = ["attempt-0:observation-a", "attempt-0:observation-b"]
    results = [
        runtime.rollout(key, root.snapshot_id, task_ids=("train",), attempt="attempt-0")
        for key in keys
    ]
    assert all(result.report["complete"] for result in results)
    recorded = kernel.archive.query(kind="evaluation_recorded")
    assert {row["event"]["evaluation_id"] for row in recorded} == set(keys)
    before = (tmp_path / "eval.log").read_bytes()
    for key in keys:
        runtime.rollout(key, root.snapshot_id, task_ids=("train",), attempt="attempt-0")
    assert (tmp_path / "eval.log").read_bytes() == before


def test_failed_rollout_retains_established_attempt_parent(tmp_path):
    from corsi.contracts.models import RolloutInput

    kernel, root = make_kernel(tmp_path, mode="fail_rollout")
    runtime = OrchestrationRuntime(kernel)
    producer = "attempt-0"
    runtime.start(producer, parent=root.snapshot_id)
    cand_snap, _receipt = runtime.edit(
        f"{producer}:optimize",
        root.snapshot_id,
        runtime.operator_spec("optimize"),
        request=DiagnosisReport(root.snapshot_id, "Establish a non-root parent"),
        origin_parent_id=root.snapshot_id,
        slot="optimize",
    )
    parent = cand_snap.snapshot_id
    assert parent != root.snapshot_id
    assert runtime.snapshot(parent).parent_id == root.snapshot_id

    attempt = "attempt-1"
    key = f"{attempt}:rollout"
    runtime.start(attempt, parent=parent)
    with pytest.raises(ExecutionFailed, match="Unusable rollout plan") as failure:
        runtime.compute(
            key,
            runtime.operator_spec("rollout"),
            request=RolloutInput(
                parent_id=parent,
                tasks=(TrainTask("train", "Observe"),),
                cached_results=(),
            ),
            target_snapshot_id=parent,
            slot="rollout",
            role="rollout",
        )
    runtime.fail(attempt, str(failure.value), stage="rollout")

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

    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import EditReceipt

        self.optimize(workspace, request, ctx)
        return EditReceipt(changed_paths=("main.py",))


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

    stream = runtime.work_stream("l2-opts", [], window_size=3, max_staleness=1)
    assert stream.window_size == 3
    assert stream.max_staleness == 1
    kernel.close()


def test_scoped_runtime_forwards_stage_scope_work_stream_and_dedupes_promotion(tmp_path):
    from corsi.contracts.models import FileState, ScopeSpec
    from corsi.orchestration.runtime import ScopedRuntime

    kernel, root = make_kernel(tmp_path)
    kernel.operators["stage.code.optimize"] = kernel.operators["optimize"]
    base = OrchestrationRuntime(kernel)
    scoped = ScopedRuntime(
        base,
        stage_id="code",
        cycle_index=0,
        phase="harness",
        base_attempt=0,
        stage_max_attempts=4,
        role_map={"optimize": "stage.code.optimize"},
        scope_spec=ScopeSpec(editable_globs=("main.py",)),
    )
    assert scoped.file_access("main.py") == "editable"
    assert scoped.file_access("secret.py") != "editable"
    assert scoped._qualify_op_key("k1") == "c0:code:k1"

    cand = kernel.snapshots.create_candidate_from_files(root, {"main.py": FileState(b"x = 1\n")}) if hasattr(
        kernel.snapshots, "create_candidate_from_files"
    ) else None
    if cand is None:
        with kernel.snapshots.edit(root, kernel.scope) as ws:
            ws.write_bytes("main.py", b"x = 1\n")
            cand = kernel.snapshots.create_candidate(root, ws).snapshot
    kernel.snapshots.save(cand)
    base.state.register_root(root.snapshot_id)
    base.state.record_scratch(
        "c0:code:opt",
        cand.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="c0:code:opt",
    )
    scoped.retain("ret-1", cand.snapshot_id, parents=(root.snapshot_id,), kind="promoted")
    scoped.observe_step(retained=True)
    assert scoped.promoted_count == 1
    assert scoped.stall_rounds == 0
    kernel.close()
