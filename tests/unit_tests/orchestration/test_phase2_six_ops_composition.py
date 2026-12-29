# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit and E2E composition tests for Phase 2 six-operator architecture."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from corsi.application.recipe import validate_orthogonal_bindings
from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import (
    CandidateRecord,
    Decision,
    EditReceipt,
    EditTask,
    Insight,
    ParentSelection,
    ScopeSpec,
    ValScore,
)
from corsi.contracts.registry import OperatorRegistry, RegistryError
from corsi.kernel.hooks import GovernanceHooks
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.orchestration.operator.select.greedy_best import GreedyBest
from corsi.orchestration.orchestrator.six_stage import OrthogonalSixStageOrchestrator
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.orchestration.search import (
    complementary_parent_pairs,
    exploration_saturation,
    failed_scratch_for_parent,
    lineage_tree,
    pareto_frontier,
)
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


@dataclass
class _Task:
    task_id: str
    split: str
    public_input: dict


class _MixKernel:
    def __init__(self, tmp_path: Path, score_fn):
        run_dir = tmp_path / "mix-run"
        self.snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="mix-run-1")
        self.archive = Archive(run_dir, "mix-run-1", snapshots={"mix-run-1": self.snapshots})
        self.journal = Journal(self.archive)
        self.scope = ScopeGuard(ScopeSpec(editable_globs=("prompts/**",), readonly_globs=("README.md",)))
        self.run_state = RunState(
            archive=self.archive,
            journal=self.journal,
            snapshots=self.snapshots,
            scope=self.scope,
        )
        self.hooks = GovernanceHooks(default_timeout=30.0)
        self.events = None
        self.operators = {}
        self.config = {"run_seed": 11, "primary_metric": "score"}
        self.tasks = (
            _Task("t1", "train", {"prompt": "train task one"}),
            _Task("t2", "train", {"prompt": "train task two"}),
            _Task("v1", "val", {"prompt": "secret validation task"}),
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
        score = float(self._score_fn(snapshot_id, split))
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
            "metrics": {"score": score},
            "conditions": {"primary_metric": "score"},
            "items": [
                {"task_id": tid, "repetition": 0, "scores": {"score": score}, "public_feedback": {"score": score}}
                for tid in (task_ids or ("t1", "t2"))
            ],
        }
        if split == "val":
            self.run_state.record_val_score(
                evaluation_id,
                ValScore(
                    snapshot_id=snapshot_id,
                    evaluation_id=evaluation_id,
                    conditions_id="cond-mix",
                    metrics={"score": score},
                    per_task_scores={"v1": score},
                ),
            )
        return report


def _seed_runtime(tmp_path: Path, score_fn):
    kernel = _MixKernel(tmp_path, score_fn)
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts" / "main.md").write_bytes(b"baseline prompt\n")
    (seed_dir / "README.md").write_bytes(b"doc\n")
    root = kernel.snapshots.capture(seed_dir, ("prompts/main.md", "README.md"))
    kernel.journal.event(
        f"snapshot:{root.snapshot_id}",
        "snapshot_recorded",
        snapshot=kernel.snapshot_reference(root.snapshot_id),
    )
    kernel.run_state.register_root(root.snapshot_id)
    return kernel, OrchestrationRuntime(kernel), root


def test_search_pure_queries_library(tmp_path: Path):
    r0 = CandidateRecord(
        snapshot_id="r0",
        base_snapshot_id="r0",
        origin_parent_id="r0",
        step_key="root",
        tier="retained",
        outcome="retained",
        train_task_scores={"t1": 1.0, "t2": 0.0},
        child_scratch_count=4,
        child_retained_count=1,
    )
    p1 = CandidateRecord(
        snapshot_id="p1",
        base_snapshot_id="r0",
        origin_parent_id="r0",
        step_key="s1",
        tier="retained",
        outcome="retained",
        parents=("r0",),
        train_task_scores={"t1": 0.0, "t2": 1.0},
    )
    p2 = CandidateRecord(
        snapshot_id="p2",
        base_snapshot_id="r0",
        origin_parent_id="r0",
        step_key="s2",
        tier="scratch",
        outcome="rejected_by_filter",
        parents=(),
    )
    vals = {
        "r0": ValScore(snapshot_id="r0", evaluation_id="e0", conditions_id="c", metrics={"score": 0.6, "cost": 2.0}),
        "p1": ValScore(snapshot_id="p1", evaluation_id="e1", conditions_id="c", metrics={"score": 0.8, "cost": 3.0}),
    }
    assert lineage_tree((r0, p1, p2)) == {"r0": ("p1",)}
    assert exploration_saturation(r0) == 2.0
    assert pareto_frontier(
        (r0, p1, p2),
        vals,
        metrics=("score", "cost"),
        directions={"score": "maximize", "cost": "minimize"},
    ) == ("r0", "p1")
    assert complementary_parent_pairs((r0, p1, p2), top_k=1) == (("r0", "p1"),)

    _, rt, root = _seed_runtime(tmp_path, lambda _s, _p: 0.5)
    rt.state.record_scratch("sc-1", "sc-1-id", base_snapshot_id=root.snapshot_id, origin_parent_id=root.snapshot_id, step_key="k1")
    from corsi.contracts.models import DecisionSummary

    rt.state.attach_filter_decision("flt-1", "sc-1-id", DecisionSummary("guard", False, "reject", "dup"))
    assert len(failed_scratch_for_parent(rt.state, root.snapshot_id)) == 1


def test_registry_readonly_roles_and_recipe_validation():
    registry = OperatorRegistry()
    registry.register_readonly_role(
        "distiller",
        "arbor_distiller",
        module="corsi.orchestration.search.queries",
        implementation="failed_scratch_for_parent",
        execution_mode="in_process",
        writes_insights=True,
    )
    entry = registry.resolve_role("distiller", "arbor_distiller")
    assert entry.permission == "readonly"
    assert entry.writes_insights is True
    with pytest.raises(RegistryError):
        registry.register_readonly_role(
            "optimize",
            "bad_role",
            module="corsi.orchestration.search.queries",
            implementation="failed_scratch_for_parent",
        )

    ok_errors = validate_orthogonal_bindings(
        {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "ahe_debugger", "required_capabilities": ["llm"]},
            "optimize": {"use": "skillopt_update", "required_capabilities": ["llm"]},
            "filter": [{"use": "resource_guard"}, {"use": "rrsi_critic"}],
            "gate": {"use": "retention_cost_gate"},
            "distiller": {"use": "arbor_distiller", "writes_insights": True},
        },
        worker_present=True,
        trainer_present=False,
    )
    assert ok_errors == []

    bad_errors = validate_orthogonal_bindings(
        {
            "module_router": {"use": "bad_router", "permission": "workspace_write"},
            "optimize": {"use": "bad_opt", "writes_insights": True},
            "diagnose": {"use": "needs_trainer", "required_capabilities": ["trainer"]},
            "filter": [],
        },
        worker_present=False,
        trainer_present=False,
    )
    assert len(bad_errors) == 4


def test_cross_algorithm_six_ops_mix_e2e(tmp_path: Path):
    def _score(snap_id: str, split: str) -> float:
        del split
        content = kernel.snapshots.load(snap_id).files["prompts/main.md"].content
        return 0.9 if b"INSIGHT_APPLIED" in content else 0.5

    kernel, rt, root = _seed_runtime(tmp_path, _score)
    observed: dict[str, object] = {"diagnose_insights": [], "val_blocked": 0}

    class _Diagnose:
        execution_mode = "in_process"

        def run(self, request, ctx):
            with pytest.raises(StatePermissionError):
                ctx.state.val_score(root.snapshot_id)
            observed["val_blocked"] = int(observed["val_blocked"]) + 1
            insights = ctx.state.insights(focus_paths=("prompts/main.md",), kinds=("pitfall",))
            observed["diagnose_insights"] = insights
            if insights:
                return EditTask(focus_paths=("prompts/main.md",), instruction="INSIGHT_APPLIED better prompt")
            return EditTask(focus_paths=("prompts/main.md",), instruction="BAD_DRAFT")

    class _Optimize:
        execution_mode = "in_process"

        def edit(self, workspace, request: EditTask, ctx):
            with pytest.raises(StatePermissionError):
                ctx.state.val_score(root.snapshot_id)
            observed["val_blocked"] = int(observed["val_blocked"]) + 1
            workspace.write_bytes("prompts/main.md", f"# {request.instruction}\n".encode())
            return EditReceipt(summary=request.instruction, changed_paths=("prompts/main.md",))

    class _NoveltyGuard:
        execution_mode = "in_process"

        def run(self, request, ctx):
            with pytest.raises(StatePermissionError):
                ctx.state.val_score(root.snapshot_id)
            observed["val_blocked"] = int(observed["val_blocked"]) + 1
            if request.diff.fingerprint in ctx.state.seen_diff_fingerprints():
                return Decision(True, "current scratch registered")
            return Decision(True, "novel")

    class _CriticFilter:
        execution_mode = "in_process"

        def run(self, request, ctx):
            del ctx
            if "BAD_DRAFT" in request.intent:
                return Decision(False, "anti-pattern detected", action="abort_proposal")
            return Decision(True, "looks clean")

    class _Distiller:
        execution_mode = "in_process"
        writes_insights = True

        def run(self, request, ctx):
            del ctx
            failed = request["scratch_records"][0]
            return (
                Insight(
                    kind="pitfall",
                    scope_globs=("prompts/**",),
                    summary="Avoid BAD_DRAFT wording; apply explicit concise rubric.",
                    evidence_ids=(failed.snapshot_id,),
                ),
            )

    ops = {
        "select": GreedyBest(),
        "rollout": FullOrRandomSampler(),
        "diagnose": _Diagnose(),
        "optimize": _Optimize(),
        "filter": [ResourceGuard(), _NoveltyGuard(), _CriticFilter()],
        "gate": SimpleHillclimbGate(strict=True),
        "distiller": _Distiller(),
    }
    orchestrator = OrthogonalSixStageOrchestrator(
        {"max_steps": 2, "max_repairs": 2, "train_task_ids": ("t1", "t2"), "smoke_k": 1, "smoke_floor": 0.8}
    )
    final = orchestrator.run(rt, root.snapshot_id, ops)

    assert len(observed["diagnose_insights"]) == 1
    assert observed["val_blocked"] >= 4
    scratches = rt.state.records(tiers=("scratch",))
    assert any(rec.outcome == "rejected_by_filter" for rec in scratches)
    retained = rt.state.records(tiers=("retained",))
    assert len(retained) == 2
    assert final["selected_snapshot_id"] != root.snapshot_id
    assert final["score"] == 0.9


def test_dual_parent_merge_retain(tmp_path: Path):
    kernel, rt, root = _seed_runtime(tmp_path, lambda _s, _p: 0.7)

    class _Editor:
        execution_mode = "in_process"

        def __init__(self, tag: bytes):
            self.tag = tag

        def edit(self, workspace, request: EditTask, ctx):
            del ctx
            workspace.write_bytes("prompts/main.md", self.tag)
            return EditReceipt(summary=request.instruction)

    p1, _ = rt.edit("prep-p1", root.snapshot_id, _Editor(b"branch-a\n"), request=EditTask(instruction="a"))
    rt.retain("ret-p1", p1.snapshot_id, parents=(root.snapshot_id,))
    p2, _ = rt.edit("prep-p2", root.snapshot_id, _Editor(b"branch-b\n"), request=EditTask(instruction="b"))
    rt.retain("ret-p2", p2.snapshot_id, parents=(root.snapshot_id,))

    class _PairSelect:
        execution_mode = "in_process"

        def run(self, request, ctx):
            del request, ctx
            return ParentSelection(parent_ids=(p1.snapshot_id, p2.snapshot_id), reasons=("a", "b"))

    class _MergePlanner:
        execution_mode = "in_process"

        def run(self, request, ctx):
            del request, ctx
            return EditTask(focus_paths=("prompts/main.md",), instruction="merge a and b")

    orchestrator = OrthogonalSixStageOrchestrator({"max_steps": 1})
    orchestrator.run(
        rt,
        root.snapshot_id,
        {
            "select": _PairSelect(),
            "rollout": FullOrRandomSampler(),
            "diagnose": _MergePlanner(),
            "optimize": _Editor(b"merged-ab\n"),
            "filter": ResourceGuard(),
            "gate": SimpleHillclimbGate(strict=False),
            "merge_planner": _MergePlanner(),
        },
    )
    merged_records = [rec for rec in rt.state.records(tiers=("retained",)) if len(rec.parents) == 2]
    assert len(merged_records) == 1
    assert merged_records[0].parents == (p1.snapshot_id, p2.snapshot_id)


def test_six_stage_builtin_assembly_and_extended_bindings():
    from corsi.orchestration import assembly

    entry = assembly.load("six_stage")
    assert entry.allow_extended_readonly_roles is True
    binding = assembly.assemble("six_stage", {"max_steps": 2, "smoke_k": 1})
    assert isinstance(binding.algorithm, OrthogonalSixStageOrchestrator)
    assert binding.config == {"max_steps": 2, "smoke_k": 1}

    required, fixed = assembly.configurable_bindings(
        "six_stage",
        {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "raw_passthrough"},
            "optimize": {"use": "direct_llm_patch"},
            "filter": [{"use": "resource_guard"}],
            "gate": {"use": "simple_hillclimb_gate"},
            "distiller": {"use": "arbor_distiller"},
            "module_router": {"use": "modular_rsi_module_router"},
            "merge_planner": {"use": "darwinx_merge_planner"},
        },
    )
    assert set(required) == {"select", "rollout", "diagnose", "optimize", "filter", "gate"}
    assert fixed == {}
