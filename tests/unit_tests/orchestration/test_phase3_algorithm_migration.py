# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Phase 3 tests: migrated algorithm operators, filters, AgentWorker, Archive op_kind and hooks."""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from corsi.adapters.worker.agent import AgentWorker as AdapterAgentWorker
from corsi.algorithm.ace.operators.select.ace_current_selector import ACECurrentSelector
from corsi.algorithm.arbor.operators.diagnose import ArborDistiller
from corsi.algorithm.darwinx.operators.diagnose import DarwinXMergePlanner
from corsi.algorithm.darwinx.operators.select import DarwinXComplementarySelector
from corsi.algorithm.dgm.operators.select.dgm_archive_selector import DGMArchiveSelector
from corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard import GEPAMinibatchGuard
from corsi.algorithm.hyperagents.operators.select.hyperagents_parent_selector import (
    HyperAgentsParentSelector,
)
from corsi.algorithm.modular_rsi.operators.diagnose import ModularRSIModuleRouter
from corsi.algorithm.opro.operators.diagnose.opro_history_diagnoser import OPROHistoryDiagnoser
from corsi.contracts.interfaces import AgentWorker as AgentWorkerProtocol
from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import (
    Decision,
    EditReceipt,
    EditTask,
    FilterInput,
    OperatorContext,
    ParentSelection,
    ScopeSpec,
    SelectInput,
    ValScore,
)
from corsi.contracts.registry import OperatorRegistry
from corsi.kernel.hooks import GovernanceHooks
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import (
    NoveltyAndMinibatchGuard,
)
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.orchestration.orchestrator.six_stage import OrthogonalSixStageOrchestrator
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.archive import Archive, EventValidationError
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


@dataclass
class _Task:
    task_id: str
    split: str
    public_input: dict


class _RecordingEvents:
    def __init__(self):
        self.items: list[dict] = []

    def append_observation(self, payload: dict) -> None:
        self.items.append(payload)


class _Phase3Kernel:
    def __init__(self, tmp_path: Path, score_fn):
        run_dir = tmp_path / "p3-run"
        self.snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="p3-run-1")
        self.archive = Archive(run_dir, "p3-run-1", snapshots={"p3-run-1": self.snapshots})
        self.journal = Journal(self.archive)
        self.scope = ScopeGuard(
            ScopeSpec(editable_globs=("prompts/**", "modules/**"), readonly_globs=("README.md",))
        )
        self.run_state = RunState(
            archive=self.archive,
            journal=self.journal,
            snapshots=self.snapshots,
            scope=self.scope,
        )
        self.hooks = GovernanceHooks(
            default_timeout=30.0,
            slot_timeouts={"select": 5.0, "optimize": 45.0, "rollout": 20.0},
        )
        self.events = _RecordingEvents()
        self.operators = {}
        self.config = {"run_seed": 7, "primary_metric": "score"}
        self.tasks = (
            _Task("t1", "train", {"prompt": "task 1"}),
            _Task("t2", "train", {"prompt": "task 2"}),
            _Task("v1", "val", {"prompt": "sealed val"}),
        )
        self.meter = None
        self.cancelled = lambda: False
        self.deadline = None
        self._score_fn = score_fn

    def stop_reason(self):
        return None

    def snapshot_reference(self, snapshot_id: str):
        return {"run_id": self.archive.run_id, "snapshot_id": snapshot_id}

    def evaluate(self, evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt, options
        per_task = self._score_fn(snapshot_id, split)
        if isinstance(per_task, (int, float)):
            task_scores = {tid: float(per_task) for tid in (task_ids or ("t1", "t2"))}
        else:
            task_scores = {str(k): float(v) for k, v in per_task.items()}
        avg = sum(task_scores.values()) / len(task_scores) if task_scores else 0.0
        if self.archive.get(f"snapshot:{snapshot_id}") is None:
            self.journal.event(
                f"snapshot:{snapshot_id}",
                "snapshot_recorded",
                snapshot=self.snapshot_reference(snapshot_id),
            )
        report = {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": avg},
            "conditions": {"primary_metric": "score"},
            "items": [
                {"task_id": tid, "repetition": 0, "scores": {"score": score}, "public_feedback": {"score": score}}
                for tid, score in task_scores.items()
            ],
        }
        if split == "val":
            self.run_state.record_val_score(
                evaluation_id,
                ValScore(
                    snapshot_id=snapshot_id,
                    evaluation_id=evaluation_id,
                    conditions_id="cond-p3",
                    metrics={"score": avg},
                    per_task_scores={"v1": avg},
                ),
            )
        return report


def _capture_variant(kernel: _Phase3Kernel, tmp_path: Path, name: str, files: dict[str, bytes]):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    rels = []
    for rel, content in files.items():
        dest = folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        rels.append(rel)
    snap = kernel.snapshots.capture(folder, tuple(sorted(rels)))
    kernel.journal.event(
        f"snapshot:{snap.snapshot_id}",
        "snapshot_recorded",
        snapshot=kernel.snapshot_reference(snap.snapshot_id),
    )
    return snap


def _seed(tmp_path: Path, score_fn):
    kernel = _Phase3Kernel(tmp_path, score_fn)
    root = _capture_variant(
        kernel,
        tmp_path,
        "seed",
        {
            "prompts/main.md": b"baseline prompt\n",
            "modules/alpha.py": b"def alpha():\n    return 1\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    kernel.run_state.register_root(root.snapshot_id)
    return kernel, OrchestrationRuntime(kernel), root


def test_migrated_selectors_and_opro_diagnoser_use_run_state(tmp_path: Path):
    scores: dict[str, float] = {}
    kernel, rt, root = _seed(tmp_path, lambda sid, split: scores.get(sid, 0.2))
    child = _capture_variant(
        kernel,
        tmp_path,
        "child",
        {
            "prompts/main.md": b"improved prompt\n",
            "modules/alpha.py": b"def alpha():\n    return 2\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    scores[root.snapshot_id] = 0.2
    scores[child.snapshot_id] = 0.8
    kernel.run_state.record_scratch(
        "s0:opt",
        child.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="s0:opt",
        focus_paths=("prompts/main.md",),
        intent="Make rubric explicit",
        diff_fingerprint="fp-child",
    )
    kernel.run_state.attach_rollout_scores(
        "r0",
        root.snapshot_id,
        train_metrics={"score": 0.2},
        train_task_scores={"t1": 0.2, "t2": 0.2},
    )
    kernel.run_state.attach_rollout_scores(
        "r1",
        child.snapshot_id,
        train_metrics={"score": 0.8},
        train_task_scores={"t1": 0.8, "t2": 0.8},
    )
    kernel.run_state.record_val_score(
        "v0",
        ValScore(snapshot_id=root.snapshot_id, evaluation_id="v0", conditions_id="c", metrics={"score": 0.2}),
    )
    kernel.run_state.record_val_score(
        "v1",
        ValScore(snapshot_id=child.snapshot_id, evaluation_id="v1", conditions_id="c", metrics={"score": 0.8}),
    )
    rt.retain("ret-child", child.snapshot_id, parents=(root.snapshot_id,), evidence_ids=("v1",), reason="gain")

    sel_ctx = OperatorContext(call_id="sel", config={"primary_metric": "score"}, state=rt.state.view_for("select"))
    dgm_sel = DGMArchiveSelector(method="best").run(SelectInput(step=1), sel_ctx)
    ha_sel = HyperAgentsParentSelector(method="best").run(SelectInput(step=1), sel_ctx)
    ace_sel = ACECurrentSelector().run(SelectInput(step=1), sel_ctx)
    assert dgm_sel.parent_id == child.snapshot_id
    assert ha_sel.parent_id == child.snapshot_id
    assert ace_sel.parent_id == child.snapshot_id

    diag_view = rt.state.view_for("diagnose")
    with pytest.raises(StatePermissionError):
        diag_view.val_score(root.snapshot_id)
    diag_ctx = OperatorContext(
        call_id="diag",
        config={"primary_metric": "score", "direction": "maximize"},
        state=diag_view,
    )
    task = OPROHistoryDiagnoser(history_limit=5).run(
        type("Req", (), {"focus_paths": ("prompts/main.md",)})(),
        diag_ctx,
    )
    assert isinstance(task, EditTask)
    assert "improved prompt" in task.instruction
    assert "baseline prompt" in task.instruction
    assert task.instruction.index("- score=0.2000") < task.instruction.index("- score=0.8000")


def test_filter_operators_run_without_probe(tmp_path: Path):
    kernel, rt, root = _seed(tmp_path, lambda sid, split: 0.5)
    dup = _capture_variant(
        kernel,
        tmp_path,
        "dup",
        {
            "prompts/main.md": b"same change\n",
            "modules/alpha.py": b"def alpha():\n    return 1\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    diff = rt.state.diff(dup.snapshot_id, against=root.snapshot_id)
    kernel.run_state.record_scratch(
        "old-try",
        dup.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="old-try",
        focus_paths=("prompts/main.md",),
        intent="first try",
        diff_fingerprint=diff.fingerprint,
    )
    retry_cand = _capture_variant(
        kernel,
        tmp_path,
        "retry-cand",
        {
            "prompts/main.md": b"same change\n",
            "modules/alpha.py": b"def alpha():\n    return 1\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    flt_ctx = OperatorContext(call_id="flt", config={"primary_metric": "score"}, state=rt.state.view_for("filter"))
    novelty = NoveltyAndMinibatchGuard(similarity_threshold=0.9, sample_size=2, min_gain=0.0, syntax_check=True)
    # Use a distinct candidate snapshot id with identical diff fingerprint to trigger repeat abort.
    req_dup = FilterInput(
        parent=rt.state.view(root.snapshot_id),
        candidate=rt.state.view(retry_cand.snapshot_id),
        diff=rt.state.diff(retry_cand.snapshot_id, against=root.snapshot_id),
    )
    # SnapshotStore is content-addressed so synthesize a distinct target view pointing to same diff.
    fake_cand = type("FakeCand", (), {"snapshot_id": "synthetic-dup-cand", "files": rt.state.view(dup.snapshot_id).files})()
    res_dup = novelty.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=fake_cand,
            diff=req_dup.diff,
        ),
        flt_ctx,
    )
    assert res_dup.accepted is False
    assert res_dup.action == "abort_proposal"

    bad_py = _capture_variant(
        kernel,
        tmp_path,
        "bad-py",
        {
            "prompts/main.md": b"baseline prompt\n",
            "modules/alpha.py": b"def broken(:\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    res_bad = novelty.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=rt.state.view(bad_py.snapshot_id),
            diff=rt.state.diff(bad_py.snapshot_id, against=root.snapshot_id),
        ),
        flt_ctx,
    )
    assert res_bad.accepted is False
    assert res_bad.action == "reject"

    good_py = _capture_variant(
        kernel,
        tmp_path,
        "good-py",
        {
            "prompts/main.md": b"baseline prompt\n",
            "modules/alpha.py": b"def alpha():\n    return 99\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    res_good = novelty.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=rt.state.view(good_py.snapshot_id),
            diff=rt.state.diff(good_py.snapshot_id, against=root.snapshot_id),
        ),
        flt_ctx,
    )
    assert res_good.accepted is True
    assert res_good.action == "accept"

    # GEPA filter compares Train scores without ctx.probe.
    kernel.run_state.record_scratch(
        "gepa-try",
        good_py.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="gepa-try",
        focus_paths=("modules/alpha.py",),
        intent="improve alpha",
        diff_fingerprint="fp-good",
    )
    kernel.run_state.attach_rollout_scores(
        "gepa-r0",
        root.snapshot_id,
        train_metrics={"score": 0.4},
        train_task_scores={"t1": 0.4},
    )
    kernel.run_state.attach_rollout_scores(
        "gepa-r1",
        good_py.snapshot_id,
        train_metrics={"score": 0.7},
        train_task_scores={"t1": 0.7},
    )
    gepa_res = GEPAMinibatchGuard().run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=rt.state.view(good_py.snapshot_id),
            diff=rt.state.diff(good_py.snapshot_id, against=root.snapshot_id),
        ),
        flt_ctx,
    )
    assert gepa_res.accepted is True
    assert gepa_res.action == "accept"


def test_extracted_roles_and_full_cross_algorithm_e2e(tmp_path: Path):
    scores: dict[str, dict[str, float]] = {}

    def _score_fn(snap_id: str, split: str):
        if snap_id in scores:
            return scores[snap_id]
        return {"t1": 0.3, "t2": 0.3} if split == "train" else {"v1": 0.3}

    kernel, rt, root = _seed(tmp_path, _score_fn)
    scores[root.snapshot_id] = {"t1": 0.3, "t2": 0.3}

    reg = OperatorRegistry()
    reg.register_readonly_role(
        "distiller",
        "arbor_distiller",
        module="corsi.algorithm.arbor.operators.diagnose.arbor_distiller",
        implementation="ArborDistiller",
        writes_insights=True,
    )
    reg.register_readonly_role(
        "module_router",
        "modular_rsi_router",
        module="corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_module_router",
        implementation="ModularRSIModuleRouter",
    )
    reg.register_readonly_role(
        "merge_planner",
        "darwinx_merge_planner",
        module="corsi.algorithm.darwinx.operators.diagnose.darwinx_merge_planner",
        implementation="DarwinXMergePlanner",
    )
    assert reg.resolve_role("distiller", "arbor_distiller").writes_insights is True
    assert reg.resolve_role("module_router", "modular_rsi_router").execution_mode == "in_process"

    class _Editor:
        execution_mode = "in_process"

        def edit(self, workspace, request: EditTask, ctx):
            del ctx
            target = request.focus_paths[0] if request.focus_paths else "prompts/main.md"
            text = f"# edited step\n{request.instruction[:80]}\n"
            workspace.write_bytes(target, text.encode())
            return EditReceipt(summary="edited", changed_paths=(target,))

    class _ForceRejectOnce:
        execution_mode = "in_process"

        def __init__(self):
            self.calls = 0

        def run(self, request, ctx):
            del request, ctx
            self.calls += 1
            if self.calls == 1:
                return Decision(False, "avoid overlong rubric", action="abort_proposal")
            return Decision(True, "ok", action="accept")

    ops = {
        "select": DGMArchiveSelector(method="best"),
        "rollout": FullOrRandomSampler(),
        "module_router": ModularRSIModuleRouter(max_paths=1, allowed_globs=("prompts/**", "modules/**")),
        "diagnose": OPROHistoryDiagnoser(history_limit=4),
        "optimize": _Editor(),
        "filter": [
            NoveltyAndMinibatchGuard(similarity_threshold=1.0, sample_size=2, min_gain=0.0, syntax_check=True),
            _ForceRejectOnce(),
        ],
        "distiller": ArborDistiller(max_insights=2),
        "gate": SimpleHillclimbGate(strict=False),
    }
    orch = OrthogonalSixStageOrchestrator()
    # Step 0 triggers abort_proposal -> distiller persists 4-lock Insight.
    orch.run(rt, root.snapshot_id, ops, config={"max_steps": 1, "max_repairs": 1, "train_task_ids": ("t1", "t2")})
    insights = rt.state.insights()
    assert len(insights) == 1
    assert insights[0].kind == "pitfall"
    assert insights[0].evidence_ids

    # Dual-parent complementary merge with DarwinXComplementarySelector + DarwinXMergePlanner.
    p1 = _capture_variant(
        kernel,
        tmp_path,
        "p1",
        {
            "prompts/main.md": b"p1\n",
            "modules/alpha.py": b"def alpha():\n    return 10\n",
            "modules/beta.py": b"def beta():\n    return 2\n",
            "README.md": b"doc\n",
        },
    )
    p2 = _capture_variant(
        kernel,
        tmp_path,
        "p2",
        {
            "prompts/main.md": b"p2\n",
            "modules/alpha.py": b"def alpha():\n    return 1\n",
            "modules/beta.py": b"def beta():\n    return 20\n",
            "README.md": b"doc\n",
        },
    )
    for sid, tmap, vscore in (
        (p1.snapshot_id, {"t1": 0.9, "t2": 0.2}, 0.55),
        (p2.snapshot_id, {"t1": 0.2, "t2": 0.9}, 0.55),
    ):
        kernel.run_state.record_scratch(
            f"sc-{sid[:8]}",
            sid,
            base_snapshot_id=root.snapshot_id,
            origin_parent_id=root.snapshot_id,
            step_key=f"sc-{sid[:8]}",
            focus_paths=("modules/alpha.py",),
            intent="branch",
            diff_fingerprint=f"fp-{sid[:8]}",
        )
        kernel.run_state.attach_rollout_scores(
            f"ro-{sid[:8]}",
            sid,
            train_metrics={"score": vscore},
            train_task_scores=tmap,
        )
        kernel.run_state.record_val_score(
            f"va-{sid[:8]}",
            ValScore(snapshot_id=sid, evaluation_id=f"va-{sid[:8]}", conditions_id="c", metrics={"score": vscore}),
        )
        rt.retain(f"rt-{sid[:8]}", sid, parents=(root.snapshot_id,), evidence_ids=(f"va-{sid[:8]}",))

    comp_sel = DarwinXComplementarySelector().run(
        SelectInput(step=2, allow_pair=True),
        OperatorContext(call_id="cs", state=rt.state.view_for("select")),
    )
    assert isinstance(comp_sel, ParentSelection)
    assert set(comp_sel.parent_ids) == {p1.snapshot_id, p2.snapshot_id}

    merge_task = DarwinXMergePlanner().run(
        {"parent_ids": comp_sel.parent_ids},
        OperatorContext(call_id="mp", state=rt.state.view_for("diagnose")),
    )
    assert isinstance(merge_task, EditTask)
    assert "Merge complementary changes" in merge_task.instruction

    # Verify GovernanceHooks emitted events carrying op_kind, slot, and resolved slot timeout.
    assert kernel.events.items
    sel_events = [item for item in kernel.events.items if item.get("metadata", {}).get("slot") == "select"]
    assert sel_events
    assert sel_events[0]["metadata"]["op_kind"] == "compute"
    assert sel_events[0]["metadata"]["timeout_s"] == 5.0


def test_agent_worker_sync_protocol_and_archive_op_result(tmp_path: Path):
    calls: list[tuple[str, tuple]] = []

    class _DummyAdapter:
        name = "dummy"

    worker = AdapterAgentWorker(_DummyAdapter(), worker_label="Dummy")

    async def _fake_aask(prompt):
        calls.append(("aask", (prompt,)))
        return f"reply:{prompt}"

    async def _fake_aedit(workspace_dir, instruction, scope, **kwargs):
        calls.append(("aedit", (workspace_dir, instruction, scope)))
        return {"ok": True, "kwargs": kwargs}

    worker.aask = _fake_aask  # type: ignore[method-assign]
    worker.aedit = _fake_aedit  # type: ignore[method-assign]

    assert isinstance(worker, AgentWorkerProtocol)
    assert worker.ask("hello") == "reply:hello"
    assert worker.edit(tmp_path, "fix bug", scope="s")["ok"] is True
    assert worker.run("ping") == "reply:ping"
    assert worker.run("patch", workspace=tmp_path, scope="s")["ok"] is True
    assert [name for name, _ in calls] == ["aask", "aedit", "aask", "aedit"]

    archive = Archive(tmp_path / "arch", "run-op-1")
    now = datetime.now(UTC).isoformat()
    archive.append(
        {
            "record_id": "start-1",
            "run_id": "run-op-1",
            "occurred_at": now,
            "kind": "attempt_started",
            "attempt_id": "a1",
        }
    )
    archive.append(
        {
            "record_id": "op-1",
            "run_id": "run-op-1",
            "occurred_at": now,
            "kind": "op_result",
            "attempt_id": "a1",
            "op_kind": "compute",
            "slot": "select",
            "status": "completed",
        }
    )
    archive.append(
        {
            "record_id": "st-1",
            "run_id": "run-op-1",
            "occurred_at": now,
            "kind": "stage_result",
            "attempt_id": "a1",
            "stage": "select",
            "status": "completed",
            "op_kind": "compute",
            "slot": "select",
        }
    )
    with pytest.raises(EventValidationError, match="Invalid op_kind"):
        archive.append(
            {
                "record_id": "op-bad",
                "run_id": "run-op-1",
                "occurred_at": now,
                "kind": "op_result",
                "attempt_id": "a1",
                "op_kind": "bogus",
                "slot": "select",
                "status": "completed",
            }
        )


def test_builtin_registry_discovers_readonly_roles_without_imports(monkeypatch):
    import builtins

    from corsi.orchestration.registry import builtin_registry

    def _no_import(*args, **kwargs):
        raise AssertionError("Discovery must not import implementations")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", _no_import)
        reg = builtin_registry()
        distiller = reg.resolve_role("distiller", "arbor_distiller")
        merge_planner = reg.resolve_role("merge_planner", "darwinx_merge_planner")
        comp_sel = reg.resolve_role("select", "darwinx_complementary_selector")
        router = reg.resolve_role("module_router", "modular_rsi_module_router")
    assert distiller.writes_insights is True
    assert merge_planner.execution_mode == "in_process"
    assert comp_sel.execution_mode == "in_process"
    assert router.execution_mode == "in_process"


def test_jev_and_jiuwen_guards_run_without_probe(tmp_path: Path):
    import json

    from corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_source_prompt_guard import (
        JiuwenSourcePromptGuard,
    )
    from corsi.algorithm.model_harness_rsi.operators.filter.jev_prob_guard import (
        JevProbAndLatencyGuard,
    )
    from corsi.contracts.models import ScopeView

    kernel, rt, root = _seed(tmp_path, lambda sid, split: 0.5)
    flt_ctx = OperatorContext(call_id="flt-p3", state=rt.state.view_for("filter"))

    jev = JevProbAndLatencyGuard(max_p95_latency_ms=100.0)
    missing_ref = jev.run(
        FilterInput(parent=rt.state.view(root.snapshot_id), candidate=rt.state.view(root.snapshot_id), diff=()),
        flt_ctx,
    )
    assert missing_ref.accepted is False
    assert missing_ref.action == "reject"

    seed_ref = json.dumps(
        {
            "model_id": "seed-m",
            "base_model": "base/model",
            "parent_model_ids": [],
            "lineage_op": "seed",
            "blob_sha256": None,
        }
    ).encode()
    cand_view = ScopeView("cand-m", {"model/checkpoint_ref.json": seed_ref})
    good_jev = jev.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=cand_view,
            diff=(),
            rollout={
                "snapshot_id": "cand-m",
                "items": [{"status": "graded", "scores": {"interface_valid": 1.0, "latency_ms": 20.0}}],
            },
        ),
        flt_ctx,
    )
    assert good_jev.accepted is True

    prompt_guard = JiuwenSourcePromptGuard(prompt_source={"path": "harness/prompt.py", "symbols": ["build_prompt"]})
    p_view = ScopeView("p", {"harness/prompt.py": b"def build_prompt():\n    return 'a'\n"})
    c_view = ScopeView("c", {"harness/prompt.py": b"def build_prompt():\n    return 'b'\n"})
    from corsi.contracts.validation import InvalidEvaluationResult

    with pytest.raises(InvalidEvaluationResult, match="candidate_report"):
        prompt_guard.run(FilterInput(parent=p_view, candidate=c_view, diff=()), flt_ctx)


def test_lifecycle_conclude_gate_retains_in_run_state(tmp_path: Path):
    from corsi.contracts.models import FileState
    from corsi.kernel.dispatch.worker import encode
    from corsi.substrate.storage.snapshot_store import build_snapshot

    kernel, rt, root = _seed(tmp_path, lambda sid, split: 0.6)
    child_files = dict(root.files)
    child_files["prompts/main.md"] = FileState(b"retained update\n")
    child = kernel.snapshots.save(build_snapshot(child_files, parent=root))
    rt.state.record_scratch(
        "attempt-0:optimize",
        child.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="attempt-0",
    )
    kernel.journal.event(
        f"snapshot:{child.snapshot_id}",
        "snapshot_recorded",
        snapshot=kernel.snapshot_reference(child.snapshot_id),
    )
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    rt.record_candidate(
        "attempt-0",
        root.snapshot_id,
        {"snapshot_id": child.snapshot_id, "diff": encode(())},
        {"conditions": {"tasks": [("t1", "v1")], "primary_metric": "score"}},
    )
    rec = rt.state.record(child.snapshot_id)
    assert rec.tier == "scratch"
    assert rec.base_snapshot_id == root.snapshot_id


def test_agent_worker_unwraps_candidate_directory_and_minimize_selectors(tmp_path: Path):
    from corsi.contracts.evaluation import RolloutBatch
    from corsi.substrate.storage.snapshot_store import CandidateDirectory

    kernel, rt, root = _seed(tmp_path, lambda sid, split: 0.5)
    seen = {}

    worker = AdapterAgentWorker(object())

    async def _fake_aedit(ws_dir, instruction, scope, **kwargs):
        seen["args"] = (ws_dir, instruction, scope, kwargs)
        return "done"

    worker.aedit = _fake_aedit
    ws_path = tmp_path / "ws"
    ws_path.mkdir()
    cand_dir = CandidateDirectory(ws_path, root.snapshot_id, kernel.scope)
    assert worker.edit(cand_dir, "tighten") == "done"
    assert seen["args"][0] == ws_path
    assert seen["args"][1] == "tighten"
    assert seen["args"][2] == kernel.scope.spec

    # RolloutBatch hardest_task_ids & select_evidence respect direction='minimize'.
    batch = RolloutBatch(
        key="b-min",
        snapshot_ids=(root.snapshot_id,),
        evaluation_id="e-min",
        items=(
            {"task_id": "easy", "scores": {"loss": 0.1}},
            {"task_id": "hard", "scores": {"loss": 0.9}},
        ),
        metrics={"loss": 0.5},
        per_task_scores={"easy": 0.1, "hard": 0.9},
        primary_metric="loss",
    )
    assert batch.hardest_task_ids(1, direction="minimize") == ("hard",)
    assert batch.hardest_task_ids(1, direction="maximize") == ("easy",)
    assert "hard" in batch.select_evidence(max_traces=1, direction="minimize")

    # DGM, HyperAgents, DarwinX selectors honor direction='minimize'.
    worse = _capture_variant(kernel, tmp_path, "worse", {"prompts/main.md": b"worse\n"})
    kernel.run_state.record_scratch(
        "s-w",
        worse.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="s-w",
    )
    kernel.run_state.retain("r-w", worse.snapshot_id, parents=(root.snapshot_id,))
    kernel.run_state.record_val_score(
        "v0",
        ValScore(snapshot_id=root.snapshot_id, evaluation_id="v0", conditions_id="c1", metrics={"loss": 0.2}),
    )
    kernel.run_state.record_val_score(
        "v1",
        ValScore(snapshot_id=worse.snapshot_id, evaluation_id="v1", conditions_id="c1", metrics={"loss": 0.8}),
    )
    min_ctx = OperatorContext(
        call_id="sel-min",
        config={"primary_metric": "loss", "direction": "minimize"},
        state=rt.state.view_for("select"),
    )
    assert DGMArchiveSelector(method="best").run(SelectInput(step=1), min_ctx).parent_id == root.snapshot_id
    assert HyperAgentsParentSelector(method="best").run(SelectInput(step=1), min_ctx).parent_id == root.snapshot_id
    assert DarwinXComplementarySelector().run(SelectInput(step=1, allow_pair=False), min_ctx).parent_id == (
        root.snapshot_id
    )


def test_algorithm_guards_extra_digest_missing_snapshot_and_empty_graded(tmp_path: Path):
    import json

    from corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_source_prompt_guard import (
        JiuwenSourcePromptGuard,
    )
    from corsi.algorithm.model_harness_rsi.operators.filter.jev_prob_guard import (
        JevProbAndLatencyGuard,
    )
    from corsi.contracts.models import ScopeView
    from corsi.substrate.sandbox.gateways.chat import system_behavior_digest

    _kernel, rt, root = _seed(tmp_path, lambda sid, split: 0.5)
    flt_ctx = OperatorContext(call_id="flt-alg", state=rt.state.view_for("filter"))

    # JiuwenSourcePromptGuard.run reads extra['declared_paths'] and rejects unchanged system digest.
    guard = JiuwenSourcePromptGuard(prompt_source={"path": "harness/prompt.py", "symbols": ["build"]})
    digest = system_behavior_digest([{"role": "system", "content": "same prompt behavior"}])
    usage_entry = {
        "type": "model_usage",
        "agent_id": "trusted-gateway",
        "request_audit": {"system_behavior_sha256": digest},
    }
    exec_call = {"stage": "execute", "result": {"status": "completed", "output": {"trace": [usage_entry]}}}
    grade_call = {"stage": "grade", "result": {"scores": {"resolved": 1}}}
    item = {
        "task_id": "t1",
        "status": "graded",
        "score_source": "graded",
        "repetition": 0,
        "calls": [exec_call, grade_call],
    }
    parent_rep = {
        "snapshot_id": "p",
        "split": "train",
        "complete": True,
        "conditions": {"tasks": [("t1", "c1")]},
        "items": [item],
    }
    cand_rep = {
        "snapshot_id": "c",
        "split": "train",
        "complete": True,
        "conditions": {"tasks": [("t1", "c1")]},
        "items": [item],
    }
    from corsi.contracts.models import FileChange

    req_jiuwen = FilterInput(
        parent=ScopeView("p", {"harness/prompt.py": b"def build():\n    return 'a'\n"}),
        candidate=ScopeView("c", {"harness/prompt.py": b"def build():\n    return 'b'\n"}),
        diff=(FileChange("harness/prompt.py", "modified"),),
        rollout=parent_rep,
        declared_paths=("harness/prompt.py",),
        candidate_report=cand_rep,
    )
    verdict = guard.run(req_jiuwen, flt_ctx)
    assert verdict.accepted is False and "unchanged" in verdict.reason

    # GEPAMinibatchGuard.run handles missing snapshots without KeyError.
    gepa = GEPAMinibatchGuard()
    gepa_res = gepa.run(
        FilterInput(
            parent=ScopeView("missing-p", {"prompts/main.md": b"a"}),
            candidate=ScopeView("missing-c", {"prompts/main.md": b"b"}),
            diff=(),
        ),
        flt_ctx,
    )
    assert gepa_res.accepted is True

    # JevProbAndLatencyGuard.run slices to probe_task_count and rejects 0 graded items.
    seed_ref = json.dumps(
        {
            "model_id": "m0",
            "base_model": "base",
            "parent_model_ids": [],
            "lineage_op": "seed",
            "blob_sha256": None,
        }
    ).encode()
    jev = JevProbAndLatencyGuard(probe_task_count=1, max_p95_latency_ms=100.0)
    cand_view = ScopeView("cand-j", {"model/checkpoint_ref.json": seed_ref})
    zero_graded = jev.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=cand_view,
            diff=(),
            rollout={"snapshot_id": "cand-j", "items": [{"task_id": "t1", "status": "error"}]},
        ),
        flt_ctx,
    )
    assert zero_graded.accepted is False and zero_graded.action == "reject"
    sliced_ok = jev.run(
        FilterInput(
            parent=rt.state.view(root.snapshot_id),
            candidate=cand_view,
            diff=(),
            rollout={
                "snapshot_id": "cand-j",
                "items": [
                    {"task_id": "t1", "status": "graded", "scores": {"interface_valid": 1.0, "latency_ms": 10.0}},
                    {"task_id": "t2", "status": "error"},
                ],
            },
        ),
        flt_ctx,
    )
    assert sliced_ok.accepted is True


def test_opro_and_hgm_resilience_regressions():
    from types import SimpleNamespace

    from corsi.algorithm.hgm.orchestrator import Orchestrator as HGMOrchestrator
    from corsi.algorithm.opro.orchestrator import OPROOrchestrator
    from corsi.contracts.models import DiagnosisReport
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    # OPRO: BudgetExhausted during initial rollout finishes cleanly instead of crashing.
    finished: list[tuple] = []

    class _OproRt:
        config = {"primary_metric": "score"}
        tasks = (SimpleNamespace(task_id="t1", split="train", public_input={}),)

        @staticmethod
        def view(_snap):
            return SimpleNamespace(files={"p.md": b"init"})

        @staticmethod
        def file_access(_path):
            return "editable"

        @staticmethod
        def record(_k, v):
            return v

        @staticmethod
        def rollout(*_args, **_kwargs):
            raise BudgetExhausted("token_limit")

        @staticmethod
        def finish_selected(reason, evals, selected):
            finished.append((reason, evals, selected))
            return {"status": "stopped", "reason": reason}

    opro_out = OPROOrchestrator().run(SimpleNamespace(runtime=_OproRt(), root="r0"))
    assert opro_out == {"status": "stopped", "reason": "token_limit"}
    assert finished == [("token_limit", [], None)]

    # HGM: failed evaluate job records None observation; DiagnosisReport preserves plan.
    eval_state = {
        "nodes": {"root": {"snapshot": "r0", "observations": {}, "evaluations": []}},
        "work": {"e1": {"node": "root", "task": "t1"}},
        "completed": 0,
        "stop": None,
    }
    HGMOrchestrator._consume(
        SimpleNamespace(),
        SimpleNamespace(),
        eval_state,
        SimpleNamespace(key="e1", failed=True, value=None, error=RuntimeError("boom")),
        "correct",
        [],
    )
    assert eval_state["nodes"]["root"]["observations"]["t1"] is None
    assert eval_state["completed"] == 1

    submitted: list[dict] = []
    diag = DiagnosisReport(parent_snapshot_id="r0", summary="fix", plan='{"format":"custom.v1"}')
    diag_state = {
        "nodes": {"root": {"snapshot": "r0", "observations": {}, "evaluations": []}},
        "work": {"a0:diagnose": {"attempt": "a0", "parent": "root", "reference": "ref-0"}},
        "completed": 0,
        "stop": None,
    }
    fake_rt = SimpleNamespace(
        evaluation_report=lambda _ref: {"conditions": {}},
        finish_attempt=lambda *a, **kw: None,
    )
    HGMOrchestrator._consume(
        fake_rt,
        SimpleNamespace(),
        diag_state,
        SimpleNamespace(key="a0:diagnose", failed=False, value=diag, error=None),
        "correct",
        submitted,
    )
    assert submitted and submitted[0]["task"] is diag and submitted[0]["task"].plan == diag.plan
