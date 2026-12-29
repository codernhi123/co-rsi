# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for orthogonal kernel primitives on OrchestrationRuntime."""

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import (
    Decision,
    EditReceipt,
    EditTask,
    Insight,
    OpSpec,
    ScopeSpec,
    TaskPoolRef,
)
from corsi.kernel.hooks import GovernanceHooks
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


@dataclass
class _FakeTask:
    task_id: str
    split: str
    public_input: dict


class _FakeKernel:
    def __init__(self, tmp_path: Path):
        run_dir = tmp_path / "prim-run"
        self.archive = Archive(run_dir, "prim-run-1")
        self.journal = Journal(self.archive)
        self.snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="prim-run-1")
        self.archive = Archive(run_dir, "prim-run-1", snapshots={"prim-run-1": self.snapshots})
        self.journal = Journal(self.archive)
        self.scope = ScopeGuard(ScopeSpec(editable_globs=("prompts/**",), readonly_globs=("README.md",)))
        self.run_state = RunState(
            archive=self.archive,
            journal=self.journal,
            snapshots=self.snapshots,
            scope=self.scope,
        )
        self.hooks = GovernanceHooks(default_timeout=30.0, slot_timeouts={"filter": 5.0})
        self.events = None
        self.operators = {}
        self.config = {"run_seed": 7, "primary_metric": "score"}
        self.tasks = (
            _FakeTask("train-1", "train", {"prompt": "solve easy math addition problem"}),
            _FakeTask("val-1", "val", {"prompt": "secret validation benchmark question for holdout"}),
            _FakeTask("test-1", "test", {"prompt": "sealed final test question never exposed"}),
        )
        self.meter = None
        self.cancelled = lambda: False
        self.deadline = None
        self.eval_calls: list[tuple] = []

    def stop_reason(self):
        return None

    def snapshot_reference(self, snapshot_id: str):
        return {
            "run_id": self.archive.run_id,
            "snapshot_id": snapshot_id,
        }

    def budget_snapshot(self):
        from corsi.contracts.models import BudgetSnapshot

        return BudgetSnapshot(tokens_used=12, token_limit=100, cost_used=0.05, cost_limit=1.0)

    def evaluate(self, evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        self.eval_calls.append((evaluation_id, snapshot_id, split, task_ids))
        score = 0.9 if snapshot_id != self._root_id else 0.5
        report = {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": score},
            "conditions": {"primary_metric": "score"},
            "items": [
                {"task_id": tid, "repetition": 0, "scores": {"score": score}, "public_feedback": {"ok": True}}
                for tid in (task_ids or ("train-1",))
            ],
        }
        if split == "val":
            from corsi.contracts.models import ValScore

            self.run_state.record_val_score(
                evaluation_id,
                ValScore(
                    snapshot_id=snapshot_id,
                    evaluation_id=evaluation_id,
                    conditions_id="cond-fixed",
                    metrics={"score": score},
                    per_task_scores={"val-1": score},
                ),
            )
        return report


def _make_runtime(tmp_path: Path):
    kernel = _FakeKernel(tmp_path)
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts" / "p.md").write_bytes(b"v0\n")
    (seed_dir / "README.md").write_bytes(b"readme\n")
    root = kernel.snapshots.capture(seed_dir, ("prompts/p.md", "README.md"))
    kernel._root_id = root.snapshot_id
    kernel.run_state.register_root(root.snapshot_id)
    return kernel, OrchestrationRuntime(kernel), root


class _FastSelect:
    execution_mode = "in_process"

    def __init__(self):
        self.calls = 0
        self.pids: list[int] = []

    def run(self, request, ctx):
        self.calls += 1
        self.pids.append(os.getpid())
        retained = ctx.state.records(tiers=("retained",))
        return retained[-1].snapshot_id


class _SimpleEditor:
    def edit(self, workspace, request: EditTask, ctx):
        assert request.instruction
        workspace.write_bytes("prompts/p.md", f"v1: {request.instruction}\n".encode())
        return EditReceipt(summary="updated prompt", changed_paths=("prompts/p.md",))


class _AbortFilter:
    execution_mode = "in_process"

    def run(self, request, ctx):
        return Decision(False, "unsafe pattern", action="abort_proposal")


class _NeverCalledFilter:
    execution_mode = "in_process"

    def __init__(self):
        self.called = False

    def run(self, request, ctx):
        self.called = True
        return Decision(True, "ok")


class _Distiller:
    execution_mode = "in_process"
    writes_insights = True

    def run(self, request, ctx):
        return (
            Insight(
                kind="pitfall",
                scope_globs=("prompts/**",),
                summary="Avoid repeating abort edits.",
                evidence_ids=(request,),
            ),
        )


class _SlowSubprocessEditor:
    execution_mode = "subprocess"

    def __init__(self, pid_file: str = ""):
        self.pid_file = pid_file

    def edit(self, workspace, request, ctx):
        import subprocess
        import sys

        del workspace, request, ctx
        if self.pid_file:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            Path(self.pid_file).write_text(str(child.pid), encoding="utf-8")
        time.sleep(10.0)
        return EditReceipt(summary="late")


class _ValPeekingSubprocessEditor:
    execution_mode = "subprocess"

    @staticmethod
    def edit(workspace, request, ctx):
        del workspace, request
        ctx.state.val_score("any-snapshot")
        return EditReceipt(summary="should-fail")


class _StateReadingSubprocessEditor:
    execution_mode = "subprocess"

    @staticmethod
    def edit(workspace, request, ctx):
        records = ctx.state.records(tiers=("retained",))
        assert len(records) >= 1
        root_id = records[0].snapshot_id
        view = ctx.state.view(root_id)
        assert b"v0" in view.files["prompts/p.md"]
        fps = ctx.state.seen_diff_fingerprints()
        assert isinstance(fps, frozenset)
        insights = ctx.state.insights(focus_paths=("prompts/p.md",))
        assert isinstance(insights, tuple)
        diff = ctx.state.diff(root_id, against=root_id)
        assert diff.fingerprint == ""
        workspace.write_bytes("prompts/p.md", f"subprocess:{request.instruction}:{len(records)}\n".encode())
        return EditReceipt(summary=f"seen={len(records)}", changed_paths=("prompts/p.md",))


class _FakeAsyncResponse:
    def __init__(self, content: str, model: str = "fake-model"):
        self.content = content
        self.response_model = model
        self.usage_metadata = None


class _FakeAsyncModel:
    metering = "external"

    def __init__(self, reply: str = "pong"):
        self.reply = reply
        self.calls: list[dict] = []

    async def invoke(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeAsyncResponse(self.reply)

    async def stream(self, **kwargs):
        del kwargs
        yield _FakeAsyncResponse(self.reply)


def test_compute_in_process_speed_and_idempotency(tmp_path: Path, monkeypatch):
    _, rt, root = _make_runtime(tmp_path)
    selector = _FastSelect()

    def _forbid_popen(*args, **kwargs):
        del args, kwargs
        raise AssertionError("in-process compute must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

    first = rt.compute("s0:sel", selector, request={"step": 0}, slot="select")
    assert first == root.snapshot_id
    assert selector.calls == 1
    assert selector.pids == [os.getpid()]

    second = rt.compute("s0:sel", selector, request={"step": 0}, slot="select")
    assert second == root.snapshot_id
    assert selector.calls == 1
    assert selector.pids == [os.getpid()]


def test_edit_filter_rollout_evaluate_retain_flow(tmp_path: Path):
    kernel, rt, root = _make_runtime(tmp_path)
    task = EditTask(focus_paths=("prompts/p.md",), instruction="tighten wording")

    with pytest.raises(ValueError):
        rt.edit(
            "bad-scope",
            root.snapshot_id,
            _SimpleEditor(),
            request=task,
            scope_override=ScopeSpec(editable_globs=("README.md",)),
        )

    cand, receipt = rt.edit("s0:opt0", root.snapshot_id, _SimpleEditor(), request=task)
    kernel.journal.event(
        f"snapshot:{cand.snapshot_id}",
        "snapshot_recorded",
        snapshot=kernel.snapshot_reference(cand.snapshot_id),
    )
    assert isinstance(receipt, EditReceipt)
    assert rt.state.record(cand.snapshot_id).tier == "scratch"
    assert rt.state.record(cand.snapshot_id).intent == "tighten wording"

    second_filter = _NeverCalledFilter()
    decision = rt.compute(
        "s0:flt0",
        [_AbortFilter(), second_filter],
        request={},
        target_snapshot_id=cand.snapshot_id,
    )
    assert decision.action == "abort_proposal"
    assert not second_filter.called
    assert rt.state.record(cand.snapshot_id).outcome == "rejected_by_filter"
    assert len(rt.state.record(cand.snapshot_id).filter_trail) == 1

    with pytest.raises(StatePermissionError):
        rt.rollout("bad-split", cand.snapshot_id, task_ids=("val-1",))

    contaminated_pool = TaskPoolRef(
        pool_id="leaky",
        tasks=({"prompt": "secret validation benchmark question for holdout"},),
    )
    with pytest.raises(StatePermissionError):
        rt.rollout("bad-pool", cand.snapshot_id, task_pool=contaminated_pool)

    batch = rt.rollout("s0:roll", cand.snapshot_id, task_ids=("train-1",), capture_rl_tokens=True)
    assert batch.primary_score() == 0.9
    assert batch.rl_dataset_ref is None
    assert rt.state.record(cand.snapshot_id).train_task_scores["train-1"] == 0.9

    rt.evaluate("s0:val", cand.snapshot_id, "val")
    assert rt.state.val_score(cand.snapshot_id) is not None

    promoted = rt.retain("s0:retain", cand.snapshot_id, parents=(root.snapshot_id,), evidence_ids=("s0:val",))
    assert promoted.tier == "retained"
    assert rt.state.record(root.snapshot_id).child_retained_count == 1

    rt.compute("s0:distill", _Distiller(), request=cand.snapshot_id, slot="distiller")
    assert len(rt.state.view_for("diagnose").insights(focus_paths=("prompts/p.md",))) == 1

    final = rt.select_final_on_val("final:val", root=root.snapshot_id, candidates=(cand.snapshot_id,))
    assert final["selected_snapshot_id"] == cand.snapshot_id
    assert kernel.eval_calls


def test_map_ops_rng_and_budget(tmp_path: Path):
    _, rt, root = _make_runtime(tmp_path)
    results = rt.map_ops(
        "wave-1",
        (
            OpSpec(key="w1:a", operator=_FastSelect(), request={}, slot="select"),
            OpSpec(key="w1:b", operator=_SimpleEditor(), request=EditTask(instruction="wave"), base_snapshot_id=root.snapshot_id),
        ),
    )
    assert len(results) == 2
    assert all(not r.failed for r in results)
    assert results[0].value == root.snapshot_id
    assert rt.rng("step-1").random() == rt.rng("step-1").random()
    assert rt.budget.tokens_used == 12
    assert rt.budget.token_limit == 100


def test_map_ops_concurrency_thread_safety_and_speedup(tmp_path: Path):
    kernel, rt, root = _make_runtime(tmp_path)

    class _NamedEditor:
        execution_mode = "in_process"

        def __init__(self, idx: int):
            self.idx = idx

        def edit(self, workspace, request: EditTask, ctx):
            del request
            _ = ctx.state.records()
            _ = ctx.state.insights()
            rel = f"prompts/p_{self.idx}.md"
            workspace.write_bytes(rel, f"variant {self.idx}\n".encode())
            return EditReceipt(summary=f"wrote {rel}", changed_paths=(rel,))

    class _StateReader:
        execution_mode = "in_process"

        def run(self, request, ctx):
            del request
            return (len(ctx.state.records()), len(ctx.state.insights()))

    stress_specs = []
    for i in range(6):
        stress_specs.append(
            OpSpec(
                key=f"stress:e:{i}",
                operator=_NamedEditor(i),
                request=EditTask(focus_paths=(f"prompts/p_{i}.md",), instruction=f"edit {i}"),
                base_snapshot_id=root.snapshot_id,
            )
        )
        stress_specs.append(
            OpSpec(key=f"stress:r:{i}", operator=_StateReader(), request={}, slot="diagnose", role="diagnose")
        )
    stress_results = rt.map_ops("stress-wave", stress_specs, max_concurrency=4)
    assert len(stress_results) == 12
    assert all(not res.failed for res in stress_results)
    scratch_ids = {rec.snapshot_id for rec in rt.state.records(tiers=("scratch",))}
    assert len(scratch_ids) == 6
    replayed = RunState(
        archive=kernel.archive,
        journal=kernel.journal,
        snapshots=kernel.snapshots,
        scope=kernel.scope,
    )
    assert {rec.snapshot_id for rec in replayed.records(tiers=("scratch",))} == scratch_ids

    class _SlowOp:
        execution_mode = "in_process"

        @staticmethod
        def run(request, ctx):
            del ctx
            time.sleep(0.15)
            return request

    serial_specs = [
        OpSpec(key=f"bench:s:{i}", operator=_SlowOp(), request=i, slot="diagnose", role="diagnose")
        for i in range(4)
    ]
    t0 = time.perf_counter()
    serial_res = rt.map_ops("bench-serial", serial_specs, max_concurrency=1)
    serial_elapsed = time.perf_counter() - t0
    assert [r.value for r in serial_res] == [0, 1, 2, 3]

    parallel_specs = [
        OpSpec(key=f"bench:p:{i}", operator=_SlowOp(), request=i, slot="diagnose", role="diagnose")
        for i in range(4)
    ]
    t1 = time.perf_counter()
    parallel_res = rt.map_ops("bench-parallel", parallel_specs, max_concurrency=4)
    parallel_elapsed = time.perf_counter() - t1
    assert [r.value for r in parallel_res] == [0, 1, 2, 3]
    print(f"map_ops benchmark: serial={serial_elapsed:.3f}s parallel={parallel_elapsed:.3f}s")
    assert parallel_elapsed < 0.45
    assert parallel_elapsed < serial_elapsed * 0.65


def test_edit_timeout_enforcement_and_slot_state_and_rollout_batch_codec(tmp_path: Path):
    from corsi.contracts.evaluation import RolloutBatch
    from corsi.kernel.dispatch.worker import decode, encode

    kernel, rt, root = _make_runtime(tmp_path)
    kernel.hooks = GovernanceHooks(default_timeout=30.0, slot_timeouts={"optimize": 1.5})

    pid_file = tmp_path / "spawned.pid"
    with pytest.raises(TimeoutError):
        rt.edit(
            "slow-edit",
            root.snapshot_id,
            _SlowSubprocessEditor(pid_file=str(pid_file)),
            request=EditTask(instruction="slow"),
        )
    if pid_file.exists():
        from corsi.substrate.process.process_scope import ProcessProbe

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        proc_info = ProcessProbe().identity(child_pid)
        assert proc_info is None or proc_info["zombie"], proc_info

    @dataclass(frozen=True)
    class _StatefulReceipt:
        summary: str
        next_slot_state: dict

    class _StatefulEditor:
        execution_mode = "in_process"

        @staticmethod
        def edit(workspace, request, ctx):
            del request
            prev = ctx.slot_state or {"count": 0}
            workspace.write_bytes("prompts/p.md", b"stateful\n")
            return _StatefulReceipt(summary="ok", next_slot_state={"count": prev["count"] + 1})

    kernel.hooks = GovernanceHooks(default_timeout=30.0)
    cand, _ = rt.edit("stateful-edit", root.snapshot_id, _StatefulEditor(), request=EditTask(instruction="s"))
    assert kernel.run_state.load_slot_state("optimize") == {"count": 1}

    batch = RolloutBatch(
        key="b1",
        snapshot_ids=(root.snapshot_id,),
        evaluation_id="eval-1",
        items=({"task_id": "t1", "scores": {"score": 0.7}},),
        metrics={"score": 0.7},
        per_task_scores={"t1": 0.7},
        primary_metric="score",
    )
    decoded = decode(encode(batch))
    assert isinstance(decoded, RolloutBatch)
    assert decoded.metrics == {"score": 0.7}
    assert decoded.per_task_scores == {"t1": 0.7}

    # Multi-snapshot rollout preserves both snapshots' scores without clobbering.
    multi = rt.rollout("multi-roll", (root.snapshot_id, cand.snapshot_id), task_ids=("train-1",))
    assert f"{root.snapshot_id}:train-1" in multi.per_task_scores
    assert f"{cand.snapshot_id}:train-1" in multi.per_task_scores
    assert multi.per_task_scores[f"{root.snapshot_id}:train-1"] == 0.5
    assert multi.per_task_scores[f"{cand.snapshot_id}:train-1"] == 0.9
    assert abs(multi.metrics["score"] - 0.7) < 1e-9

    # Dict-valued TaskPoolRef converts cleanly into Task objects for tasks_override.
    captured_override: list = []
    orig_eval = kernel.evaluate

    def _capture_eval(evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        captured_override.append(options.get("tasks_override"))
        return orig_eval(evaluation_id, snapshot_id, split, attempt, task_ids, **options)

    kernel.evaluate = _capture_eval
    pool = TaskPoolRef(
        pool_id="synth",
        tasks=({"task_id": "s-1", "prompt": "unique synthetic arithmetic task"},),
    )
    rt.rollout("pool-roll", cand.snapshot_id, task_pool=pool)
    assert captured_override[-1] is not None
    assert captured_override[-1][0].task_id == "s-1"
    assert captured_override[-1][0].split == "train"


def test_real_subprocess_state_view_and_bound_model_ask(tmp_path: Path):
    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel
    from corsi.substrate.metering.llm_meter import CallContext, UsageMeter

    kernel, rt, root = _make_runtime(tmp_path)
    kernel.hooks = GovernanceHooks(default_timeout=30.0)

    # Subprocess WorkerStateView enforces role cropping across OS process boundary.
    with pytest.raises(StatePermissionError):
        rt.edit(
            "peek-val",
            root.snapshot_id,
            _ValPeekingSubprocessEditor(),
            request=EditTask(instruction="peek"),
        )

    # Subprocess WorkerStateView reads records, view, diff, insights, seen_diff_fingerprints.
    cand, receipt = rt.edit(
        "state-read",
        root.snapshot_id,
        _StateReadingSubprocessEditor(),
        request=EditTask(instruction="cross-proc"),
    )
    assert receipt.summary == "seen=1"
    assert kernel.snapshots.load(cand.snapshot_id).files["prompts/p.md"].content == b"subprocess:cross-proc:1\n"

    # BoundModel.ask() executes synchronously and records usage on UsageMeter.
    recorded: list[dict] = []
    meter = UsageMeter("run-ask", recorded.append)
    raw = _FakeAsyncModel(reply="hello-from-bound")
    metered = MeteredModel(raw, meter, provider="fake", model_name="fake-model")
    bound = BoundModel(metered, CallContext(run_id="run-ask", purpose="worker_usage", stage="diagnose"))
    assert bound.ask("ping") == "hello-from-bound"
    assert len(recorded) == 1
    assert raw.calls[0]["messages"] == [{"role": "user", "content": "ping"}]


class _SubprocessAcceptFilter:
    execution_mode = "subprocess"

    @staticmethod
    def run(request, ctx):
        del request, ctx
        return Decision(True, "sub-ok")


class _SubprocessEchoOp:
    execution_mode = "subprocess"

    @staticmethod
    def run(request, ctx):
        del ctx
        return f"sub:{request}"


class _WritingSubprocessEditor:
    execution_mode = "subprocess"

    @staticmethod
    def edit(workspace, request, ctx):
        del ctx
        workspace.write_bytes("prompts/p.md", f"from-sub:{request.instruction}\n".encode())
        return EditReceipt(summary="sub-edited", changed_paths=("prompts/p.md",))


def test_scope_override_containment_and_scoped_runtime_isolation(tmp_path: Path):
    from corsi.orchestration.primitives import _validate_scope_override
    from corsi.orchestration.runtime import ScopedRuntime

    kernel, rt, root = _make_runtime(tmp_path)
    narrow_parent = ScopeGuard(
        ScopeSpec(editable_globs=("src/*",), readonly_globs=("README.md",), no_access_globs=("secret/**",))
    )
    with pytest.raises(ValueError):
        _validate_scope_override(narrow_parent, ScopeSpec(editable_globs=("src/**",)), root)
    with pytest.raises(ValueError):
        _validate_scope_override(
            narrow_parent,
            ScopeSpec(editable_globs=("src/a.py",), readonly_globs=("secret/**",)),
            root,
        )

    stage_rt = ScopedRuntime(
        rt,
        stage_id="s-narrow",
        cycle_index=0,
        phase="harness",
        base_attempt=0,
        stage_max_attempts=1,
        scope_spec=ScopeSpec(editable_globs=("prompts/p.md",)),
    )
    with pytest.raises(ValueError):
        stage_rt.edit(
            "widen-edit",
            root.snapshot_id,
            _SimpleEditor(),
            request=EditTask(instruction="widen"),
            scope_override=ScopeSpec(editable_globs=("prompts/**",)),
        )
    with pytest.raises(ValueError):
        stage_rt.work_stream(
            "widen-stream",
            [
                {
                    "key": "e1",
                    "kind": "edit",
                    "parent_id": root.snapshot_id,
                    "task": EditTask(instruction="widen"),
                    "scope_override": ScopeSpec(editable_globs=("prompts/**",)),
                }
            ],
        )


def test_subprocess_edit_crash_recovery_preserves_modified_workspace(tmp_path: Path):
    import hashlib

    from corsi.orchestration.subprocess_exec import execute_edit_subprocess

    kernel, _rt, root = _make_runtime(tmp_path)
    exec_id = f"{kernel.archive.run_id}:crash-rec:0"
    lease_id = hashlib.sha256(exec_id.encode("utf-8")).hexdigest()
    managed = kernel.snapshots.provision_workspace(
        root,
        kernel.scope,
        workspace_parent=kernel.archive.directory / "workspaces",
        lease_id=lease_id,
        execution_id=exec_id,
    )
    (managed.path / "prompts" / "p.md").write_bytes(b"recovered-edit\n")

    class _RecoveredExecutor:
        def __init__(self):
            self.executed = False

        def recover(self, eid):
            from corsi.kernel.dispatch.worker import encode

            assert eid == exec_id
            return {"status": "completed", "value": encode(EditReceipt(summary="recovered"))}

        def execute(self, *args, **kwargs):
            self.executed = True
            raise AssertionError("Should recover without re-executing")

    from corsi.contracts.models import OperatorContext

    kernel.executor = _RecoveredExecutor()
    cand_result, receipt = execute_edit_subprocess(
        kernel,
        "crash-rec",
        {"module": __name__, "name": "_WritingSubprocessEditor", "config": {}},
        parent_snap=root,
        effective_scope=kernel.scope,
        workspace_policy={},
        request=EditTask(instruction="recover"),
        ctx=OperatorContext(call_id="c1"),
        slot="optimize",
        timeout_s=10.0,
        validate_fn=None,
    )
    assert not kernel.executor.executed
    assert receipt.summary == "recovered"
    assert cand_result.snapshot is not None
    assert cand_result.diff and cand_result.diff[0].path == "prompts/p.md"
    assert cand_result.snapshot.files["prompts/p.md"].content == b"recovered-edit\n"


def test_subprocess_cancel_trainer_scope_id_and_mapping_map_ops(tmp_path: Path):
    from corsi.contracts.models import FilterInput
    from corsi.orchestration.capabilities import _build_subprocess_trainer_config
    from corsi.orchestration.subprocess_exec import _cancelled_fn
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    kernel, rt, root = _make_runtime(tmp_path)
    kernel.cancelled = lambda: True
    assert _cancelled_fn(kernel)() is True
    with pytest.raises(BudgetExhausted):
        rt.compute("cancelled-op", _FastSelect(), request={}, slot="select")

    # Distinct scope_id across different edit keys for BoundTrainer.
    kernel.cancelled = lambda: False
    seen_ids: list[str] = []
    kernel.trainer = {"module": "fake", "name": "Fake"}
    kernel._trainer_configuration = lambda key, role, parent, exec_id: (seen_ids.append(exec_id) or {"scope_id": exec_id})
    c0 = _build_subprocess_trainer_config(kernel, role="optimize", key="s0:opt0", snapshot_id=root.snapshot_id)
    c1 = _build_subprocess_trainer_config(kernel, role="optimize", key="s0:opt1", snapshot_id=root.snapshot_id)
    assert c0["scope_id"] != c1["scope_id"]
    assert "s0:opt0" in c0["scope_id"] and "s0:opt1" in c1["scope_id"]
    kernel.trainer = None
    del kernel._trainer_configuration

    # Multi-filter list mixing in-process and subprocess filter.
    flt_req = FilterInput(
        parent=rt.state.view(root.snapshot_id),
        candidate=rt.state.view(root.snapshot_id),
        diff=rt.state.diff(root.snapshot_id, against=root.snapshot_id),
    )
    decisions = rt.compute(
        "multi-flt",
        [_NeverCalledFilter(), _SubprocessAcceptFilter()],
        request=flt_req,
        target_snapshot_id=root.snapshot_id,
    )
    assert decisions.accepted is True

    # run_map_ops routes Mapping edit OpSpec and concurrent subprocess compute wave.
    wave = rt.map_ops(
        "sub-wave",
        [
            OpSpec(
                key="me-1",
                operator={"module": __name__, "name": "_WritingSubprocessEditor", "config": {}},
                base_snapshot_id=root.snapshot_id,
                request=EditTask(instruction="mapped"),
                slot="optimize",
            ),
            OpSpec(key="mc-1", operator=_SubprocessEchoOp(), request="a", slot="diagnose", role="diagnose"),
            OpSpec(key="mc-2", operator=_SubprocessEchoOp(), request="b", slot="diagnose", role="diagnose"),
        ],
        max_concurrency=2,
    )
    by_key = {item.key: item for item in wave}
    assert by_key["me-1"].error is None
    assert by_key["me-1"].value[0].snapshot_id != root.snapshot_id
    assert by_key["mc-1"].value == "sub:a"
    assert by_key["mc-2"].value == "sub:b"


def test_gate_sanitization_asymmetric_and_incomparable_and_retain_snapshot(tmp_path: Path):
    from corsi.contracts.models import GateInput, ValScore
    from corsi.contracts.validation import InvalidEvaluationResult

    kernel, rt, root = _make_runtime(tmp_path)
    seen = {}

    class _InspectGate:
        role = "gate"
        execution_mode = "in_process"

        def run(self, request, _ctx):
            seen["cand"] = request.candidate_val
            seen["parent"] = request.parent_val
            return Decision(True, "ok")

    full_val = {
        "evaluation_id": "eval-val",
        "snapshot_id": root.snapshot_id,
        "split": "val",
        "complete": True,
        "metrics": {"score": 1.0},
        "coverage": {"attempted": 1, "graded": 1, "total": 1},
        "conditions": {"conditions_id": "c1", "tasks": [("t1", "v1")]},
        "items": [
            {
                "task_id": "t1",
                "repetition": 0,
                "status": "graded",
                "scores": {"score": 1.0},
                "private_answer": "SECRET",
                "calls": [{"stage": "execute", "result": {"token_usage": {"complete": True}}}],
            }
        ],
    }
    rt.compute(
        "asym-gate",
        _InspectGate(),
        request=GateInput(
            candidate_val=full_val,
            parent_val=ValScore(
                snapshot_id=root.snapshot_id,
                evaluation_id="ev-p",
                conditions_id="c1",
                metrics={"score": 0.5},
            ),
        ),
        slot="gate",
        role="gate",
    )
    assert "SECRET" not in str(seen["cand"])

    bad_val_a = dict(full_val, conditions={"conditions_id": "c1", "tasks": [("t1", "v1")]})
    bad_val_b = dict(full_val, conditions={"conditions_id": "c2", "tasks": [("t2", "v1")]})
    with pytest.raises(InvalidEvaluationResult, match="Incomparable conditions"):
        rt.compute(
            "incomp-val",
            _InspectGate(),
            request=GateInput(candidate_val=bad_val_a, parent_val=bad_val_b),
            slot="gate",
            role="gate",
        )
    # Deterministic replay from call:{key}:terminal.
    with pytest.raises(InvalidEvaluationResult, match="Incomparable conditions"):
        rt.compute(
            "incomp-val",
            _InspectGate(),
            request=GateInput(candidate_val=bad_val_a, parent_val=bad_val_b),
            slot="gate",
            role="gate",
        )

    train_a = dict(full_val, split="train", conditions={"conditions_id": "t1"})
    train_b = dict(full_val, split="train", conditions={"conditions_id": "t2"})
    with pytest.raises(InvalidEvaluationResult, match="comparable conditions"):
        rt.compute(
            "incomp-train",
            _InspectGate(),
            request=GateInput(candidate_val=train_a, parent_val=train_b, full_feedback=True),
            slot="gate",
            role="gate",
        )

    cand, _receipt = rt.edit(
        "ret:opt",
        root.snapshot_id,
        _SimpleEditor(),
        request=EditTask(focus_paths=("prompts/p.md",), instruction="retain me"),
    )
    rt.retain("ret:keep", cand.snapshot_id, parents=(root.snapshot_id,), kind="promoted")
    assert kernel.archive.query(kind="snapshot_recorded", snapshot=kernel.snapshot_reference(cand.snapshot_id))
