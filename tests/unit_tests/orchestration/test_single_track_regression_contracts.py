# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression contracts for single-track primitive, operator, and recovery fixes."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

from corsi.contracts.models import (
    ArtifactRef,
    Decision,
    DiagnosisReport,
    EditReceipt,
    FilterInput,
    GateInput,
    OperatorContext,
    RolloutInput,
    RolloutPlan,
    ScopeView,
    SelectInput,
    Selection,
    TrainTask,
)
from corsi.kernel.dispatch.worker import decode, encode
from corsi.orchestration.capabilities import _make_record_callback
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.orchestration.operator.gate.retention_cost_gate import RetentionCostGate
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.orchestration.operator.select.greedy_best import GreedyBest
from corsi.orchestration.primitives import (
    _build_call_input_payload,
    _invoke_edit_operator,
    _invoke_read_operator,
    _record_call_identity,
    _resolve_call_attempt_id,
    _save_call_terminal,
    _subprocess_read_params,
    run_rollout,
)
from corsi.orchestration.runtime import ScopedRuntime
from corsi.orchestration.subprocess_exec import _execution_id
from corsi.substrate.storage.run_events import event_context


def test_in_process_record_callback_writes_plain_json_and_terminal_attaches_artifacts(tmp_path):
    collector: list[dict[str, str]] = []
    cb_kernel = SimpleNamespace(archive=SimpleNamespace(directory=tmp_path))
    cb = _make_record_callback(cb_kernel, "attempt-0:diagnose", collector)
    payload = {"nested": {"flag": True, "values": [1, 2]}, "name": "ok"}
    cb("diag-meta", payload)

    assert len(collector) == 1
    written = json.loads((tmp_path / collector[0]["path"]).read_text(encoding="utf-8"))
    assert written == payload
    assert "$map" not in written

    saved_journal: dict[str, object] = {}
    saved_events: list[tuple[str, str, dict]] = []
    term_ref = {"path": "runtime/term.json", "sha256": "t"}
    op_ref = {"path": collector[0]["path"], "sha256": "o"}

    class FakeJournal:
        def get(self, key):
            return saved_journal.get(key)

        def put(self, key, value):
            saved_journal[key] = value
            return value

        def event(self, key, kind, **kwargs):
            saved_events.append((key, kind, kwargs))

    class FakeArchive:
        def get(self, key):
            mapping = {
                "attempt-0:start": {},
                "runtime:call:attempt-0:diagnose:terminal": {"event": {"artifacts": [term_ref]}},
                "attempt-0:diagnose:artifacts:0": {"event": {"artifacts": [op_ref]}},
            }
            return mapping.get(key)

    kernel = SimpleNamespace(journal=FakeJournal(), archive=FakeArchive())
    _save_call_terminal(kernel, "attempt-0:diagnose", "completed", stage="diagnose", op_kind="compute")
    assert saved_events[0][2]["artifacts"] == [term_ref, op_ref]


def test_canonical_execution_id_omits_prim_prefix():
    kernel = SimpleNamespace(archive=SimpleNamespace(run_id="run-42"))
    assert _execution_id(kernel, "compute", "attempt-0:select") == "run-42:attempt-0:select"
    assert _execution_id(kernel, "edit", "attempt-0:optimize") == "run-42:attempt-0:optimize"


def test_base_operator_run_preserves_subclass_overrides_and_pairwise_delegation():
    ctx = OperatorContext(
        call_id="c-1",
        config={"direction": "maximize", "primary_metric": "score", "seed": 7},
    )

    class CustomSelect(GreedyBest):
        def select(self, versions, history, ctx):
            return Selection("custom-parent")

    assert CustomSelect().run(SelectInput(versions=(), history=()), ctx).parent_id == "custom-parent"

    class CustomSampler(FullOrRandomSampler):
        def plan_rollout(self, parent, train_tasks, cached_results, ctx):
            return RolloutPlan(("custom-task",))

    rollout_req = RolloutInput(parent_id="p0", tasks=(TrainTask("t1", "{}"),), cached_results=())
    assert CustomSampler().run(rollout_req, ctx).task_ids == ("custom-task",)

    snap = ScopeView("s0", {"a.py": b"x = 1\n"})
    filter_req = FilterInput(parent=snap, candidate=snap, diff=(), rollout=None)

    class CustomResourceGuard(ResourceGuard):
        def check(self, parent, candidate, diff, rollout, ctx):
            return Decision(False, "custom-resource")

    assert CustomResourceGuard().run(filter_req, ctx).reason == "custom-resource"

    class CustomNoveltyGuard(NoveltyAndMinibatchGuard):
        def check(self, parent, candidate, diff, rollout, ctx):
            return Decision(False, "custom-novelty")

    assert (
        CustomNoveltyGuard(0.9, 2, 0.0, True).run(filter_req, ctx).reason == "custom-novelty"
    )

    class CustomHillclimb(SimpleHillclimbGate):
        def decide(self, candidate_val, parent_val, ctx):
            return Decision(False, "custom-hillclimb")

    gate_req = GateInput(candidate_val={"metrics": {"score": 1.0}}, parent_val={"metrics": {"score": 0.0}})
    assert CustomHillclimb().run(gate_req, ctx).reason == "custom-hillclimb"

    class CustomRetention(RetentionCostGate):
        def decide(self, candidate_val, parent_val, ctx):
            return Decision(False, "custom-retention")

    assert (
        CustomRetention("cost", 0.5, 0.5, 0.0, 10.0).run(gate_req, ctx).reason == "custom-retention"
    )

    class PairedHillclimb(SimpleHillclimbGate):
        def decide_paired(self, cand_report, parent_report, pairwise, ctx):
            return Decision(True, f"paired:{pairwise['tag']}")

    class PairedRetention(RetentionCostGate):
        def decide_paired(self, cand_report, parent_report, pairwise, ctx):
            return Decision(True, f"ret-paired:{pairwise['tag']}")

    paired_req = replace(gate_req, pairwise_report={"tag": "ok"})
    assert PairedHillclimb().run(paired_req, ctx).reason == "paired:ok"
    assert PairedRetention("cost", 0.5, 0.5, 0.0, 10.0).run(paired_req, ctx).reason == "ret-paired:ok"


def test_simple_hillclimb_gate_supports_full_feedback_train_gate():
    gate = SimpleHillclimbGate(strict=True)
    ctx = OperatorContext(call_id="g1", config={"primary_metric": "score", "direction": "maximize"})
    cond = {"tasks": [["t1", 1]], "conditions_id": "cond-1"}
    parent = {"split": "train", "complete": True, "metrics": {"score": 0.4}, "conditions": cond}
    child = {"split": "train", "complete": True, "metrics": {"score": 0.8}, "conditions": cond}
    decision = gate.run(GateInput(candidate_val=child, parent_val=parent, full_feedback=True), ctx)
    assert decision.accepted is True


def test_scoped_runtime_qualifies_rollout_and_injects_phase_and_handoff():
    captured: dict[str, object] = {}

    class BaseRuntime:
        config = {"run_seed": 11}
        operators = {"diagnose": {"module": "m", "name": "D"}}
        run_id = "r1"
        scope_spec = None

        def rollout(self, key, snapshot_id, **kwargs):
            captured["rollout"] = (key, snapshot_id, kwargs)
            return SimpleNamespace(report={})

        def compute(self, key, operator, **kwargs):
            captured["compute"] = (key, kwargs)
            return "diag"

        def edit(self, key, base_snapshot, editor, **kwargs):
            captured["edit"] = (key, kwargs)
            return "edited"

    kernel = SimpleNamespace(operators={"diagnose": {"module": "m", "name": "D"}}, scope=None, events=None)
    base_rt = BaseRuntime()
    base_rt.kernel = kernel
    scoped = ScopedRuntime(
        base_rt,
        stage_id="stage_harness",
        phase="harness",
        cycle_index=2,
        base_attempt=3,
        stage_max_attempts=4,
        coevolution_handoff={"a_to_h_guidance_active": True},
    )

    scoped.rollout("attempt-0:train", "snap-0", attempt="attempt-0")
    _, _, r_kw = captured["rollout"]
    assert r_kw["attempt"] == "attempt-3-c2-stage_harness"

    snap = ScopeView("snap-0", {})
    from corsi.contracts.models import DiagnoseInput, EditTask

    scoped.compute(
        "attempt-0:diagnose",
        kernel.operators["diagnose"],
        request=DiagnoseInput(parent=snap, rollout={}),
    )
    _, c_kw = captured["compute"]
    assert c_kw["config_override"]["composite_phase"] == "harness"
    assert c_kw["config_override"]["composite_stage"] == "stage_harness"
    assert c_kw["config_override"]["composite_cycle"] == 2
    assert c_kw["request"].coevolution_handoff == {"a_to_h_guidance_active": True}

    scoped.compute(
        "attempt-0:gate",
        kernel.operators["diagnose"],
        request=GateInput(candidate_val={"metrics": {"score": 1.0}}, parent_val={"metrics": {"score": 0.0}}),
    )
    _, g_kw = captured["compute"]
    assert g_kw["config_override"]["composite_phase"] == "harness"
    assert g_kw["request"].coevolution_handoff == {"a_to_h_guidance_active": True}

    scoped.edit("attempt-0:optimize", "snap-0", kernel.operators["diagnose"], request=EditTask(instruction="d"))
    _, e_kw = captured["edit"]
    assert e_kw["config_override"]["composite_phase"] == "harness"
    assert e_kw["request"].coevolution_handoff == {"a_to_h_guidance_active": True}
    assert "extra_inputs" not in e_kw


def test_duck_typed_custom_operators_in_process_and_subprocess_method_selection():
    class DuckDiagnoser:
        def diagnose(self, parent, rollout, ctx):
            return DiagnosisReport(parent.snapshot_id, "duck-diag")

    called: list[str] = []

    class DuckEditor:
        def optimize(self, workspace, diagnosis, ctx):
            called.append(diagnosis.summary)
            return EditReceipt(summary=f"duck-opt:{diagnosis.summary}")

    snap = ScopeView("p0", {"a.py": b"1\n"})
    ctx = OperatorContext(call_id="c1", config={})
    from corsi.contracts.models import DiagnoseInput

    diag = _invoke_read_operator(DuckDiagnoser(), DiagnoseInput(parent=snap, rollout={}), ctx)
    assert diag.summary == "duck-diag"
    receipt = _invoke_edit_operator(DuckEditor(), MagicMock(), diag, ctx)
    assert called == ["duck-diag"]
    assert isinstance(receipt, EditReceipt)

    spec_in = {"module": __name__, "name": "DuckDiagnoser", "config": {}}
    _, method = _subprocess_read_params(DuckDiagnoser(), spec_in, SimpleNamespace(), "diagnose")
    assert method == "run"

    class PureCallable:
        def __call__(self, request, ctx):
            return "ok"

    _, call_method = _subprocess_read_params(PureCallable(), spec_in, SimpleNamespace(), "custom")
    assert call_method == "__call__"


def test_run_rollout_binds_event_context_and_preserves_configured_repetitions():
    seen: dict[str, object] = {}

    class FakeKernel:
        config = {"primary_metric": "score"}
        archive = None
        run_state = SimpleNamespace(
            record=lambda *_: None,
            has_record=lambda *_: False,
            attach_rollout_scores=lambda *_, **__: None,
        )
        hooks = SimpleNamespace(
            resolve_timeout=lambda *_, **__: 10.0,
            attribution=lambda *_, **__: {},
            emit_event=lambda *_, **__: None,
        )
        events = None

        def evaluate(self, snapshot_id, split, *args, **kwargs):
            seen["ctx"] = dict(event_context.get())
            seen["kwargs"] = dict(kwargs)
            return {
                "evaluation_id": kwargs.get("evaluation_id", args[0] if args else "e"),
                "snapshot_id": snapshot_id,
                "split": split,
                "complete": True,
                "items": [],
            }

    plan = RolloutPlan(task_ids=("t1", "t2"), repetitions=1)
    run_rollout(FakeKernel(), "attempt-4:train", "snap-1", plan=plan, attempt="attempt-4")
    assert seen["ctx"]["call_id"] == "attempt-4:rollout"
    assert seen["ctx"]["attempt_id"] == "attempt-4"
    assert seen["ctx"]["stage"] == "rollout"
    assert "repetitions" not in seen["kwargs"]


def test_stream_managed_key_terminal_and_identity_artifacts_implementation():
    saved_journal: dict[str, object] = {}
    saved_events: list[tuple[str, str, dict]] = []

    class FakeJournal:
        def get(self, key):
            return saved_journal.get(key)

        def put(self, key, value):
            saved_journal[key] = value
            return value

        def event(self, key, kind, **kwargs):
            saved_events.append((key, kind, kwargs))

    class FakeArchive:
        def get(self, key):
            return {} if key == "attempt-00000002:start" else None

    kernel = SimpleNamespace(
        journal=FakeJournal(),
        archive=FakeArchive(),
        operators={"optimize": {"module": "m", "name": "Opt", "config": {}}},
    )
    managed_key = "hgm:work:25:attempt-00000002:optimize"
    assert _resolve_call_attempt_id(kernel.archive, managed_key) == "attempt-00000002"
    _save_call_terminal(kernel, managed_key, "completed", stage="edit", op_kind="edit", snapshot_id="s-2")
    assert saved_journal[f"call:{managed_key}:terminal"]["stage"] == "optimize"
    assert saved_events[0][2]["attempt_id"] == "attempt-00000002"

    ref = ArtifactRef("attempt-0:reflect", "ace-reflection")
    ctx = OperatorContext(call_id="c-edit", config={"run_id": "run-xyz"})
    _record_call_identity(
        kernel,
        "attempt-0:optimize",
        stage="optimize",
        role="edit",
        request=DiagnosisReport("s-0", "d"),
        slot="optimize",
        base_snapshot="s-0",
        ctx=ctx,
        raw_artifacts={"reflection": ref},
    )
    rec = saved_journal["call:attempt-0:optimize:identity"]
    assert rec["implementation"] == {"module": "m", "name": "Opt", "config": {}}
    decoded = decode(rec["input"])
    assert decoded["parent"] == "s-0"
    assert decoded["ctx"].config["run_id"] == "run-xyz"
    assert decoded["artifacts"]["reflection"] == ref


def test_resource_guard_deduplicates_from_filter_input():
    from corsi.contracts.models import ScopeSpec

    parent = ScopeView("p0", {"a.py": b"x = 1\n"})
    cand = ScopeView("c0", {"a.py": b"x = 2\n"})
    ctx = OperatorContext(
        call_id="f1",
        state=SimpleNamespace(scope_spec=ScopeSpec(editable_globs=("*.py",))),
    )
    req = FilterInput(
        parent=parent,
        candidate=cand,
        diff=(),
        rollout=None,
        candidate_values={"a.py": b"x = 2\n"},
        reference_values=({"a.py": b"x = 2\n"},),
    )
    decision = ResourceGuard().run(req, ctx)
    assert decision.accepted is False
    assert "duplicate_instruction" in decision.reason


def test_build_call_input_payload_includes_diagnose_and_filter_artifacts():
    ref = ArtifactRef("attempt-1:optimize", "ahe-manifest")
    snap = ScopeView("s1", {"solver.py": b"pass\n"})
    diag_payload = _build_call_input_payload(
        "attempt-2:diagnose",
        "diagnose",
        SimpleNamespace(parent=snap, rollout={"evaluation_id": "e1"}),
        raw_artifacts={"previous_manifest": ref},
    )
    assert diag_payload["parent"] == "s1"
    assert diag_payload["report"] == {"evaluation_id": "e1"}
    assert diag_payload["artifacts"]["previous_manifest"] == ref

    flt_payload = _build_call_input_payload(
        "attempt-1:filter",
        "filter",
        FilterInput(parent=snap, candidate=snap, diff=(), rollout=None),
        raw_artifacts={"manifest": ref},
    )
    assert flt_payload["artifacts"]["manifest"] == ref
    assert decode(encode(flt_payload))["artifacts"]["manifest"] == ref


def test_subprocess_edit_defers_workspace_cleanup_until_caller_releases(tmp_path):
    import hashlib

    from corsi.contracts.models import EditTask
    from corsi.orchestration.subprocess_exec import execute_edit_subprocess
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    kernel, root = make_kernel(tmp_path)
    exec_id = f"{kernel.archive.run_id}:defer-clean:0"
    lease_id = hashlib.sha256(exec_id.encode("utf-8")).hexdigest()
    managed = kernel.snapshots.provision_workspace(
        root,
        kernel.scope,
        workspace_parent=kernel.archive.directory / "workspaces",
        lease_id=lease_id,
        execution_id=exec_id,
    )
    (managed.path / "main.py").write_bytes(b"deferred = True\n")
    cleanup_out: list = []

    class _RecoveredExecutor:
        def recover(self, eid):
            return {"status": "completed", "value": encode(EditReceipt(summary="ok"))}

        def execute(self, *args, **kwargs):
            raise AssertionError("Should recover without executing")

    kernel.executor = _RecoveredExecutor()
    cand_result, receipt = execute_edit_subprocess(
        kernel,
        "defer-clean",
        {"module": "tests.unit_tests.kernel.test_orthogonal_primitives", "name": "_WritingSubprocessEditor", "config": {}},
        parent_snap=root,
        effective_scope=kernel.scope,
        workspace_policy={},
        request=EditTask(instruction="edit"),
        ctx=OperatorContext(call_id="defer-clean"),
        slot="optimize",
        timeout_s=10.0,
        validate_fn=None,
        cleanup_out=cleanup_out,
    )
    assert receipt.summary == "ok"
    assert cand_result.snapshot is not None
    assert len(cleanup_out) == 1
    active = [
        lease
        for lease in kernel.snapshots.workspaces.list_leases()
        if lease.state == "active"
    ]
    assert len(active) == 1
    cleanup_out[0]()
    still_active = [
        lease
        for lease in kernel.snapshots.workspaces.list_leases()
        if lease.state == "active"
    ]
    assert still_active == []


def test_epoch_batch_sampler_accepts_single_track_call_ids():
    import pytest

    from corsi.orchestration.operator.rollout.epoch_batch import EpochBatchSampler

    sampler = EpochBatchSampler(batch_size=2, num_epochs=2, seed=42)
    tasks = tuple(TrainTask(f"train-{i}", "{}") for i in range(3))

    plan0 = sampler.plan_rollout("p0", tasks, (), OperatorContext(call_id="attempt-0:rollout", config={}))
    plan1 = sampler.plan_rollout("p0", tasks, (), OperatorContext(call_id="attempt-1:rollout", config={}))
    plan_bare = sampler.plan_rollout("p0", tasks, (), OperatorContext(call_id="attempt-0", config={}))

    assert plan0 == plan_bare
    assert len(plan0.task_ids) == 2
    assert len(plan1.task_ids) == 1
    assert set(plan0.task_ids) | set(plan1.task_ids) == {"train-0", "train-1", "train-2"}

    with pytest.raises(ValueError, match="Runner attempt-N identity"):
        sampler.plan_rollout("p0", tasks, (), OperatorContext(call_id="custom-call", config={}))


def test_unlaunched_start_record_consumes_retry_ordinal_and_stops():
    import pytest

    from corsi.kernel.dispatch.worker import ExecutionFailed
    from corsi.orchestration.subprocess_exec import execute_read_subprocess_steps

    saved_journal: dict[str, object] = {
        "attempt-0:diagnose:start:0": {"execution_id": "r1:attempt-0:diagnose:0", "ordinal": 0, "started_at": 1e12}
    }

    class FakeJournal:
        def get(self, key):
            return saved_journal.get(key)

        def put(self, key, value):
            saved_journal[key] = value
            return value

        def event(self, *args, **kwargs):
            pass

    class NeverRecoverExecutor:
        def recover(self, exec_id):
            return None

    class Hooks:
        def emit_event(self, *args, **kwargs):
            pass

        def attribution(self, *args, **kwargs):
            return {}

    kernel = SimpleNamespace(
        archive=SimpleNamespace(run_id="r1", directory=None),
        journal=FakeJournal(),
        executor=NeverRecoverExecutor(),
        config={"max_retries": 1},
        run_state=SimpleNamespace(view_for=lambda role: None),
        hooks=Hooks(),
        events=None,
    )
    spec = {
        "module": "corsi.orchestration.operator.diagnose.raw_passthrough",
        "name": "RawPassthrough",
        "config": {},
        "retry_safe": True,
    }
    steps = execute_read_subprocess_steps(
        kernel,
        "attempt-0:diagnose",
        spec,
        method="run",
        request=SimpleNamespace(),
        ctx=OperatorContext(call_id="attempt-0:diagnose"),
        role="diagnose",
        slot="diagnose",
        timeout_s=10.0,
    )
    req = next(steps)
    assert req.args[0] == "r1:attempt-0:diagnose:1"
    assert saved_journal["attempt-0:diagnose:execution:0"]["reason"] == "Launch was not confirmed"
    assert saved_journal["attempt-0:diagnose:start:1"] is not None

    with pytest.raises(ExecutionFailed, match="no launch"):
        steps.send({"status": "failed", "reason": "no launch", "retryable": True})


def test_spec_retry_safe_and_teardown_cancel_not_persisted():
    from corsi.orchestration.subprocess_exec import _save_execution, _spec_retry_safe

    assert _spec_retry_safe(
        {
            "module": "corsi.orchestration.operator.diagnose.raw_passthrough",
            "name": "RawPassthrough",
            "config": {},
        }
    ) is True
    assert _spec_retry_safe(
        {
            "module": "corsi.orchestration.operator.diagnose.raw_passthrough",
            "name": "RawPassthrough",
            "config": {},
            "retry_safe": False,
        }
    ) is False

    saved_journal: dict[str, object] = {}

    class FakeJournal:
        def get(self, key):
            return saved_journal.get(key)

        def put(self, key, value):
            saved_journal[key] = value
            return value

    kernel = SimpleNamespace(
        journal=FakeJournal(),
        coordinator=SimpleNamespace(cancel_token=SimpleNamespace(reason="coordinator_closed")),
    )
    _save_execution(kernel, "attempt-0:optimize", 0, {"status": "failed", "cancelled": True}, "edit")
    assert saved_journal == {}


def test_greedy_best_run_respects_frozen_request_versions():
    from corsi.contracts.models import VersionSummary

    root = VersionSummary("root", val_score=1.0, accepted_order=0)
    outside = VersionSummary("newer", val_score=9.0, accepted_order=1)

    class FakeState:
        def records(self, tiers=()):
            del tiers
            return [
                SimpleNamespace(snapshot_id=root.snapshot_id, child_scratch_count=0, child_retained_count=0),
                SimpleNamespace(snapshot_id=outside.snapshot_id, child_scratch_count=0, child_retained_count=0),
            ]

        def val_score(self, snapshot_id):
            scores = {"root": 1.0, "newer": 9.0}
            return SimpleNamespace(metrics={"score": scores[snapshot_id]})

    ctx = OperatorContext(
        call_id="attempt-2:select",
        config={"direction": "maximize", "primary_metric": "score"},
        state=FakeState(),
    )
    selected = GreedyBest().run(SelectInput(versions=(root,), history=()), ctx)
    assert selected.parent_id == "root"


def test_cache_hit_publishes_missing_call_terminal_and_archive_event():
    from corsi.orchestration.primitives import run_compute, run_edit

    saved_journal: dict[str, object] = {
        "attempt-0:diagnose": {"value": encode(DiagnosisReport("s0", "diag"))},
        "attempt-0:optimize": {"value": encode(("s1", EditReceipt(summary="edited")))},
    }
    saved_archive: dict[str, object] = {"attempt-0:start": {}}
    saved_events: list[tuple[str, str, dict]] = []

    class FakeJournal:
        def get(self, key):
            return saved_journal.get(key)

        def put(self, key, value):
            saved_journal[key] = value
            return value

        def event(self, key, kind, **kwargs):
            saved_archive[key] = {"event": {"kind": kind, **kwargs}}
            saved_events.append((key, kind, kwargs))

    class FakeArchive:
        def get(self, key):
            return saved_archive.get(key)

    kernel = SimpleNamespace(
        journal=FakeJournal(),
        archive=FakeArchive(),
        snapshots=SimpleNamespace(load=lambda sid: SimpleNamespace(snapshot_id=sid)),
    )
    diag = run_compute(
        kernel,
        "attempt-0:diagnose",
        operator=object(),
        request=SimpleNamespace(),
        slot="diagnose",
        role="diagnose",
    )
    assert diag.summary == "diag"
    assert saved_journal["call:attempt-0:diagnose:terminal"]["status"] == "completed"
    assert "attempt-0:diagnose:call-result" in saved_archive

    snap, receipt = run_edit(
        kernel,
        "attempt-0:optimize",
        "s0",
        editor=object(),
        request=SimpleNamespace(),
        slot="optimize",
    )
    assert snap.snapshot_id == "s1" and receipt.summary == "edited"
    assert saved_journal["call:attempt-0:optimize:terminal"]["status"] == "completed"
    assert "attempt-0:optimize:call-result" in saved_archive


def test_rrsi_critic_runs_in_subprocess_and_inproc_external_agent_settles_usage(tmp_path, monkeypatch):
    from corsi.algorithm.rrsi.operators.filter.rrsi_critic import RRSICritic
    from corsi.orchestration.capabilities import _resolve_llm_client
    from corsi.substrate.metering import llm_meter

    assert RRSICritic.execution_mode == "subprocess"

    recorded: list[dict] = []
    restored: list[list[dict]] = []

    class FakeRecorder:
        def __init__(self, archive):
            del archive

        def facts(self):
            return []

        def __call__(self, fact):
            recorded.append(fact)

    monkeypatch.setattr(llm_meter, "UsageRecorder", FakeRecorder)

    class RawExternalClient:
        usage_protocol = "corsi.external-agent.v1"
        metering = "external"

    fake_meter = SimpleNamespace(restore=lambda facts: restored.append(list(facts)))
    kernel = SimpleNamespace(
        model={"provider": "p", "model_name": "m", "client": {"module": "m", "name": "C"}},
        meter=fake_meter,
        archive=SimpleNamespace(run_id="r1", directory=tmp_path),
        config={"budget": {}},
    )
    monkeypatch.setattr("corsi.kernel.evaluation.managed.construct", lambda spec: RawExternalClient())
    agent = _resolve_llm_client(kernel, role="filter", key="attempt-0:filter")
    fact = {"call_id": "call-123", "context": {"run_id": "r1", "purpose": "worker_usage", "stage": "filter"}}
    agent._save(fact)
    assert recorded == [fact]
    assert restored == [[fact]]
