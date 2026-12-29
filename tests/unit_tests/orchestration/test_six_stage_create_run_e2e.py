# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real create_run E2E and P0/P1 regression tests for transitional six-operator architecture."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal

import pytest

from corsi.algorithm.darwinx.operators.select.darwinx_complementary_selector import DarwinXComplementarySelector
from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import (
    Decision,
    DecisionSummary,
    EditTask,
    FilterInput,
    GateInput,
    OperatorContext,
    OpSpec,
    RolloutPlan,
    ScopeSpec,
    ScopeView,
    UnifiedDiff,
    ValScore,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.hooks import GovernanceHooks
from corsi.kernel.hotfix import state_binding
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.orchestration.operator.gate.retention_cost_gate import RetentionCostGate
from corsi.orchestration.operator.select.greedy_best import GreedyBest
from corsi.orchestration.orchestrator.six_stage import OrthogonalSixStageOrchestrator
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.report.reporting import read_report
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe import make_config


class _NoOpEditor:
    permission: ClassVar[Literal["workspace_write"]] = "workspace_write"
    execution_mode: ClassVar[Literal["in_process"]] = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return dict(config or {})

    @staticmethod
    def edit(workspace, request, ctx):
        del workspace, request, ctx
        return "no change"


class _FakeReadonlyOptimize:
    permission: ClassVar[Literal["workspace_write"]] = "workspace_write"
    execution_mode: ClassVar[Literal["in_process"]] = "in_process"

    @staticmethod
    def run(request, ctx):
        del request, ctx
        return None


class _SlowSubprocessFilter:
    execution_mode: ClassVar[Literal["subprocess"]] = "subprocess"

    @staticmethod
    def run(request, ctx):
        import time

        del request, ctx
        time.sleep(10.0)
        return Decision(True, "slow")


class _PhaseTagEditor:
    permission: ClassVar[Literal["workspace_write"]] = "workspace_write"
    execution_mode: ClassVar[Literal["in_process"]] = "in_process"

    def __init__(self, target_path: str = "solver.py", marker: str = "stage_edited"):
        self.target_path = target_path
        self.marker = marker

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return dict(config or {})

    def edit(self, workspace, request, ctx):
        del request
        phase = ctx.config.get("composite_phase", "unknown")
        content = f"# {self.marker}:{phase}\ndef solve(x):\n    return x\n"
        workspace.write_bytes(self.target_path, content.encode("utf-8"))
        return "updated"


def _make_six_stage_config(tmp_path: Path, *, max_attempts: int = 1, filter_spec=None, extra_roles=None):
    config = make_config(tmp_path)
    config["orchestrator"]["use"] = "six_stage"
    config["orchestrator"]["config"] = {
        "max_steps": max_attempts,
        "max_repairs": 1,
    }
    config["loop"]["max_attempts"] = max_attempts
    config["loop"]["budget"]["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")
    config["orchestrator"]["operators"]["optimize"] = {
        "module": __name__,
        "name": "_NoOpEditor",
    }
    if filter_spec is not None:
        config["orchestrator"]["operators"]["filter"] = filter_spec
    if extra_roles:
        config["orchestrator"]["operators"].update(extra_roles)
    return config


@pytest.mark.unit
def test_six_stage_real_create_run_e2e_and_resume(tmp_path: Path):
    """Real edit -> list filter -> Val -> Gate retain -> metered LLM -> finish_selected -> resume."""
    config = make_config(tmp_path)
    config["orchestrator"]["use"] = "six_stage"
    # Omit max_steps and train_task_ids intentionally so defaults pull from loop.max_attempts and kernel.tasks.
    config["orchestrator"]["config"] = {"max_repairs": 1}
    config["loop"]["max_attempts"] = 1
    config["loop"]["budget"]["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")
    config["orchestrator"]["operators"]["filter"] = [
        {"use": "resource_guard", "config": {"required_entries": {"solver.py": True}}},
        {
            "use": "novelty_and_minibatch_guard",
            "config": {
                "similarity_threshold": 0.9,
                "sample_size": 1,
                "min_gain": 0.0,
                "syntax_check": True,
            },
        },
    ]
    config["orchestrator"]["operators"]["distiller"] = {"use": "arbor_distiller"}

    recipe = normalize_recipe(config, base_dir=tmp_path)
    assert isinstance(recipe.config["orchestrator"]["operators"]["filter"], list)
    assert "distiller" in recipe.config["orchestrator"]["operators"]

    run_dir = tmp_path / "run-six-stage"
    with create_run(recipe, run_dir=run_dir) as prepared:
        outcome = prepared.run()
        assert outcome["status"] == "stopped"
        assert outcome["reason"] == "attempt_limit"
        root_id = prepared.root_id
        selected_id = outcome["selected_version"]
        assert selected_id is not None and selected_id != root_id

    report = read_report(run_dir)
    assert report["root_id"] == root_id
    assert report["selected_version"] == selected_id
    assert report["recipe"]["orchestrator"] == "six_stage"
    assert len(report["accepted_versions"]) >= 1
    train_evals = [row for row in report["evaluations"] if row["split"] == "train"]
    assert train_evals and all(row["planned"] >= 1 for row in train_evals)
    assert report["usage"]["known_calls"] >= 1
    assert report["usage"]["known_tokens"] >= 20

    with resume_run(run_dir) as resumed:
        resumed_outcome = resumed.run()
        assert resumed_outcome["status"] == "stopped"
        assert resumed_outcome["selected_version"] == selected_id


@pytest.mark.unit
def test_six_stage_max_attempts_zero_minimize_hotfix_and_validate_candidate(tmp_path: Path):
    # 1) loop.max_attempts == 0 runs zero steps and selects root.
    zero_dir = tmp_path / "zero"
    zero_dir.mkdir(parents=True, exist_ok=True)
    cfg_zero = _make_six_stage_config(zero_dir, max_attempts=0)
    cfg_zero["orchestrator"]["config"] = {}
    recipe_zero = normalize_recipe(cfg_zero, base_dir=zero_dir)
    run_zero = tmp_path / "run-zero"
    with create_run(recipe_zero, run_dir=run_zero) as prepared:
        outcome = prepared.run()
        assert outcome["status"] == "stopped"
        assert outcome["selected_version"] == prepared.root_id
        zero_report = read_report(run_zero)
        assert not [row for row in zero_report["evaluations"] if row["split"] == "train"]

    # 2) hotfix.state_binding handles list-valued filter operator bindings.
    list_bound = state_binding(
        [{"module": "m", "name": "A", "config": {}}, {"module": "m", "name": "B", "config": {}}],
        tmp_path / "hf",
        revision=1,
    )
    assert isinstance(list_bound, list) and len(list_bound) == 2

    # 3) rt.edit enforces kernel.validate_candidate_resources.
    kernel, rt, root = _seed_stub_runtime(tmp_path / "vc")

    def _reject_all(files):
        del files
        raise ValueError("blocked by validate_candidate")

    kernel.validate_candidate = _reject_all
    kernel.validate_candidate_resources = lambda files: (_reject_all(files))

    class _WritePrompt:
        execution_mode = "in_process"

        @staticmethod
        def edit(workspace, request, ctx):
            del request, ctx
            workspace.write_bytes("prompts/main.md", b"changed\n")
            return "changed"

    with pytest.raises(ValueError, match="blocked by validate_candidate"):
        rt.edit("vc-1", root.snapshot_id, _WritePrompt(), request=EditTask(focus_paths=(), instruction="edit"))

    # 4) direction="minimize" honored across top_retained_ids, select_final_on_val, and smoke_floor.
    min_kernel, min_rt, min_root = _seed_stub_runtime(tmp_path / "min", direction="minimize")
    scores = {min_root.snapshot_id: 0.8}

    def _min_eval(evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt, task_ids, options
        val = scores.get(snapshot_id, 0.2)
        if split == "val":
            min_kernel.run_state.record_val_score(
                evaluation_id,
                ValScore(
                    snapshot_id=snapshot_id,
                    evaluation_id=evaluation_id,
                    conditions_id="c-min",
                    metrics={"score": val},
                ),
            )
        return {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": val},
            "conditions": {"primary_metric": "score", "metrics": {"score": {"direction": "minimize"}}},
            "items": [{"task_id": "t1", "repetition": 0, "scores": {"score": val}}],
        }

    min_kernel.evaluate = _min_eval

    class _BetterEditor:
        execution_mode = "in_process"

        @staticmethod
        def edit(workspace, request, ctx):
            del request, ctx
            workspace.write_bytes("prompts/main.md", b"better\n")
            return "better"

    cand, _ = min_rt.edit("min-opt", min_root.snapshot_id, _BetterEditor(), request=EditTask(instruction="opt"))
    scores[cand.snapshot_id] = 0.2
    min_rt.retain("min-ret", cand.snapshot_id, parents=(min_root.snapshot_id,))
    min_kernel.run_state.record_val_score(
        "v-root",
        ValScore(
            snapshot_id=min_root.snapshot_id,
            evaluation_id="v-root",
            conditions_id="c-min",
            metrics={"score": 0.8},
        ),
    )
    min_kernel.run_state.record_val_score(
        "v-cand",
        ValScore(
            snapshot_id=cand.snapshot_id,
            evaluation_id="v-cand",
            conditions_id="c-min",
            metrics={"score": 0.2},
        ),
    )
    assert min_rt.state.top_retained_ids(1, primary_metric="score", direction="minimize") == (cand.snapshot_id,)
    orch_min = OrthogonalSixStageOrchestrator({"max_steps": 1, "direction": "minimize", "final_top_k": 1})
    final_min = orch_min.run(
        min_rt,
        min_root.snapshot_id,
        {
            "select": GreedyBest(),
            "rollout": lambda req, ctx: RolloutPlan(task_ids=req.task_ids),
            "diagnose": lambda req, ctx: EditTask(focus_paths=(), instruction="x"),
            "optimize": _NoOpEditor(),
            "filter": ResourceGuard(),
            "gate": lambda req, ctx: Decision(False, "keep"),
        },
    )
    assert final_min["selected_snapshot_id"] == cand.snapshot_id


@pytest.mark.unit
def test_extended_readonly_role_rejects_workspace_write_in_normalize_recipe(tmp_path: Path):
    config = _make_six_stage_config(
        tmp_path,
        max_attempts=1,
        extra_roles={
            "bad_router": {
                "module": __name__,
                "name": "_FakeReadonlyOptimize",
            }
        },
    )
    with pytest.raises(RecipeError, match="workspace_write"):
        normalize_recipe(config, base_dir=tmp_path)


@dataclass
class _StubTask:
    task_id: str
    split: str
    public_input: dict


class _StubKernel:
    def __init__(self, tmp_path: Path, *, direction: str = "maximize", complete: bool = True, raise_budget: bool = False):
        run_dir = tmp_path / "stub-run"
        self.snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="stub-1")
        self.archive = Archive(run_dir, "stub-1", snapshots={"stub-1": self.snapshots})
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
        self.config = {"run_seed": 7, "primary_metric": "score"}
        self.tasks = (
            _StubTask("t1", "train", {"prompt": "one"}),
            _StubTask("v1", "val", {"prompt": "val"}),
        )
        self.meter = None
        self.cancelled = lambda: False
        self.deadline = None
        self._direction = direction
        self._complete = complete
        self._raise_budget = raise_budget
        self.eval_calls: list[dict] = []

    def stop_reason(self):
        return None

    def snapshot_reference(self, snapshot_id: str):
        return {"run_id": self.archive.run_id, "snapshot_id": snapshot_id}

    def evaluate(self, evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt
        if self._raise_budget and split == "train":
            raise BudgetExhausted("token_limit")
        self.eval_calls.append(
            {
                "evaluation_id": evaluation_id,
                "snapshot_id": snapshot_id,
                "split": split,
                "task_ids": task_ids,
                "options": options,
            }
        )
        report = {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": self._complete,
            "metrics": {"score": 0.4},
            "conditions": {
                "primary_metric": "score",
                "metrics": {"score": {"direction": self._direction}},
            },
            "items": [{"task_id": "t1", "repetition": 0, "scores": {"score": 0.4}}],
        }
        return report


def _seed_stub_runtime(tmp_path: Path, **kwargs):
    kernel = _StubKernel(tmp_path, **kwargs)
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "prompts").mkdir(parents=True, exist_ok=True)
    (seed / "prompts" / "main.md").write_bytes(b"seed\n")
    (seed / "README.md").write_bytes(b"readonly\n")
    root = kernel.snapshots.capture(seed, ("prompts/main.md", "README.md"))
    kernel.run_state.register_root(root.snapshot_id)
    return kernel, OrchestrationRuntime(kernel), root


@pytest.mark.unit
def test_darwinx_selector_fallback_and_role_state_view_permissions(tmp_path: Path):
    kernel, _rt, root = _seed_stub_runtime(tmp_path)
    kernel.run_state.record_val_score(
        "v0",
        ValScore(snapshot_id=root.snapshot_id, evaluation_id="v0", conditions_id="c1", metrics={"score": 0.3}),
    )
    kernel.run_state.record_scratch("sc1", "s1", base_snapshot_id=root.snapshot_id, origin_parent_id=root.snapshot_id, step_key="k1")
    kernel.run_state.retain("ret1", "s1", parents=(root.snapshot_id,))
    kernel.run_state.record_val_score(
        "v1",
        ValScore(snapshot_id="s1", evaluation_id="v1", conditions_id="c1", metrics={"score": 0.9}),
    )

    select_view = kernel.run_state.view_for("select")
    assert select_view.top_retained_ids(1, primary_metric="score", direction="maximize") == ("s1",)
    assert select_view.top_retained_ids(1, primary_metric="score", direction="minimize") == (root.snapshot_id,)

    diagnose_view = kernel.run_state.view_for("diagnose")
    with pytest.raises(StatePermissionError):
        diagnose_view.top_retained_ids(1)

    selector = DarwinXComplementarySelector()
    sel = selector.run(type("Req", (), {"allow_pair": False})(), OperatorContext(call_id="sel", state=select_view))
    assert sel.parent_id == "s1"


@pytest.mark.unit
def test_noop_edit_does_not_corrupt_retained_parent_and_replay_is_idempotent(tmp_path: Path):
    kernel, rt, root = _seed_stub_runtime(tmp_path)

    class _NoOp:
        execution_mode = "in_process"

        @staticmethod
        def edit(workspace, request, ctx):
            del workspace, request, ctx
            return "unchanged"

    cand, receipt = rt.edit("e1", root.snapshot_id, _NoOp(), request=EditTask(focus_paths=(), instruction="noop"))
    assert cand.snapshot_id == root.snapshot_id
    assert receipt.summary == "No actual diff"
    assert kernel.run_state.record(root.snapshot_id).tier == "retained"
    assert kernel.run_state.record(root.snapshot_id).outcome == "retained"

    # Even if a filter rejection targets a retained snapshot, outcome stays 'retained'.
    kernel.run_state.attach_filter_decision(
        "f-ret",
        root.snapshot_id,
        DecisionSummary(slot="filter", accepted=False, action="reject", reason="late reject"),
    )
    assert kernel.run_state.record(root.snapshot_id).outcome == "retained"
    assert len(kernel.run_state.record(root.snapshot_id).filter_trail) == 1

    # Re-committing same key is idempotent (no duplicate filter_trail entry).
    kernel.run_state.attach_filter_decision(
        "f-ret",
        root.snapshot_id,
        DecisionSummary(slot="filter", accepted=False, action="reject", reason="late reject"),
    )
    assert len(kernel.run_state.record(root.snapshot_id).filter_trail) == 1


@pytest.mark.unit
def test_greedy_best_and_retention_cost_gate_and_resource_guard_contracts(tmp_path: Path):
    kernel, _rt, root = _seed_stub_runtime(tmp_path)
    kernel.run_state.record_scratch("sc1", "s1", base_snapshot_id=root.snapshot_id, origin_parent_id=root.snapshot_id, step_key="k1")
    kernel.run_state.retain("ret1", "s1", parents=(root.snapshot_id,))
    kernel.run_state.record_val_score(
        "v0",
        ValScore(
            snapshot_id=root.snapshot_id,
            evaluation_id="v0",
            conditions_id="c1",
            metrics={"other": 99.0, "loss": 0.2, "cost": 1.0},
        ),
    )
    kernel.run_state.record_val_score(
        "v1",
        ValScore(
            snapshot_id="s1",
            evaluation_id="v1",
            conditions_id="c1",
            metrics={"other": 1.0, "loss": 0.9, "cost": 1.0},
        ),
    )
    sel_ctx = OperatorContext(
        call_id="sel",
        config={"primary_metric": "loss", "direction": "minimize"},
        state=kernel.run_state.view_for("select"),
    )
    assert GreedyBest().run(None, sel_ctx).parent_id == root.snapshot_id

    gate = RetentionCostGate(
        cost_metric="cost",
        success_threshold=0.5,
        min_retention=1.0,
        min_gain=0.1,
        max_cost=5.0,
    )
    gate_ctx = OperatorContext(
        call_id="g",
        config={"primary_metric": "score", "direction": "maximize"},
        state=kernel.run_state.view_for("gate"),
    )
    with pytest.raises(InvalidEvaluationResult):
        gate.run(
            GateInput(
                candidate_val=ValScore(
                    snapshot_id="s1",
                    evaluation_id="e1",
                    conditions_id="cond-a",
                    metrics={"score": 0.9, "cost": 1.0},
                ),
                parent_val=ValScore(
                    snapshot_id="r0",
                    evaluation_id="e0",
                    conditions_id="cond-b",
                    metrics={"score": 0.5, "cost": 1.0},
                ),
            ),
            gate_ctx,
        )
    with pytest.raises(InvalidOperatorOutput):
        gate.run(
            GateInput(
                candidate_val=ValScore(
                    snapshot_id="s1",
                    evaluation_id="e1",
                    conditions_id="cond-a",
                    metrics={"score": 0.9},
                ),
                parent_val=ValScore(
                    snapshot_id="r0",
                    evaluation_id="e0",
                    conditions_id="cond-a",
                    metrics={"score": 0.5},
                ),
            ),
            gate_ctx,
        )

    guard = ResourceGuard()
    flt_view_parent = ScopeView(snapshot_id="r0", files={"README.md": b"old"})
    flt_view_cand = ScopeView(snapshot_id="s1", files={"README.md": b"modified"})
    from corsi.contracts.models import FileChange

    flt_req = FilterInput(
        parent=flt_view_parent,
        candidate=flt_view_cand,
        diff=UnifiedDiff(
            base_snapshot_id="r0",
            target_snapshot_id="s1",
            files=(FileChange(path="README.md", kind="modified"),),
            patch="",
        ),
    )
    flt_ctx = OperatorContext(call_id="f", state=kernel.run_state.view_for("filter"))
    decision = guard.run(flt_req, flt_ctx)
    assert not decision.accepted
    assert "Scope forbids" in decision.reason


@pytest.mark.unit
def test_rollout_passthrough_map_ops_concurrency_and_six_stage_failure_guards(tmp_path: Path):
    kernel, rt, root = _seed_stub_runtime(tmp_path)
    batch = rt.rollout(
        "roll-1",
        root.snapshot_id,
        plan=RolloutPlan(task_ids=("t1",), repetitions=3, seed=42, capture_rl_tokens=True),
    )
    assert batch.rl_dataset_ref is None
    assert kernel.eval_calls[-1]["options"]["repetitions"] == 3
    assert kernel.eval_calls[-1]["options"]["seed"] == 42

    class _Echo:
        execution_mode = "in_process"

        @staticmethod
        def run(request, ctx):
            del ctx
            if request == "boom":
                raise InvalidOperatorOutput("isolated")
            return request

    results = rt.map_ops(
        "wave",
        [
            OpSpec(key="w1", operator=_Echo(), request="a", slot="custom", role="readonly"),
            OpSpec(key="w2", operator=_Echo(), request="boom", slot="custom", role="readonly"),
            OpSpec(key="w3", operator=_Echo(), request="c", slot="custom", role="readonly"),
        ],
        max_concurrency=2,
    )
    assert [r.key for r in results] == ["w1", "w2", "w3"]
    assert results[0].value == "a"
    assert isinstance(results[1].error, InvalidOperatorOutput)
    assert results[2].value == "c"

    # Baseline failure exits fail-closed without running attempt loop.
    bad_kernel, bad_rt, bad_root = _seed_stub_runtime(tmp_path / "bad", complete=False)
    del bad_kernel
    orch = OrthogonalSixStageOrchestrator({"max_steps": 2})
    res = orch.run(bad_rt, bad_root.snapshot_id, {})
    assert res["reason"] == "baseline_failed"
    assert res["complete"] is False

    # BudgetExhausted inside loop stops gracefully and runs final selection.
    _, bud_rt, bud_root = _seed_stub_runtime(tmp_path / "bud", raise_budget=True)
    ops = {
        "select": GreedyBest(),
        "rollout": lambda req, ctx: RolloutPlan(task_ids=req.task_ids),
        "diagnose": lambda req, ctx: EditTask(focus_paths=(), instruction="x"),
        "optimize": _NoOpEditor(),
        "filter": ResourceGuard(),
        "gate": lambda req, ctx: Decision(False, "nope"),
    }
    res = orch.run(bud_rt, bud_root.snapshot_id, ops)
    assert res["selected_snapshot_id"] == bud_root.snapshot_id


@pytest.mark.unit
def test_six_stage_multi_step_novelty_distinct_edits_and_midrun_resume_minimize(tmp_path: Path):
    from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard

    kernel, rt, root = _seed_stub_runtime(tmp_path / "multi", direction="minimize")
    scores = {root.snapshot_id: 0.9}

    def _eval_fn(evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt, task_ids, options
        if snapshot_id not in scores:
            scores[snapshot_id] = 0.5 if len(scores) == 1 else 0.3
        val = scores[snapshot_id]
        if split == "val":
            kernel.run_state.record_val_score(
                evaluation_id,
                ValScore(
                    snapshot_id=snapshot_id,
                    evaluation_id=evaluation_id,
                    conditions_id="c-min",
                    metrics={"score": val},
                ),
            )
        return {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": val},
            "conditions": {"primary_metric": "score", "metrics": {"score": {"direction": "minimize"}}},
            "items": [{"task_id": "t1", "repetition": 0, "scores": {"score": val}}],
        }

    kernel.evaluate = _eval_fn
    kernel.archive.directory.mkdir(parents=True, exist_ok=True)
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

    base_report = _eval_fn("baseline", root.snapshot_id, "val")
    base_report["conditions"] = {
        **base_report["conditions"],
        "tasks": [["v1", "c1"]],
        "grader": "g1",
        "runtime": "r1",
    }
    EvaluationRecorder(kernel.archive)(
        {
            "kind": "report",
            "report": {
                **base_report,
                "run_id": kernel.archive.run_id,
                "conditions_id": "c-min",
                "attempt_id": None,
                "coverage": {"planned": 1, "completed": 1},
                "items": [],
            },
        }
    )

    edit_calls: list[int] = []

    class _DistinctSingleFileEditor:
        execution_mode = "in_process"

        @staticmethod
        def edit(workspace, request, ctx):
            del request
            step_idx = len(edit_calls)
            edit_calls.append(step_idx)
            # Every step writes genuinely distinct content to the SAME file prompts/main.md.
            if step_idx == 0:
                body = b"alpha strategy one two three four five six seven\n"
            elif step_idx == 1:
                body = b"completely unrelated beta omega delta theta sigma\n"
            else:
                body = b"completely unrelated beta omega delta theta sigma\n"
            workspace.write_bytes("prompts/main.md", body)
            _ = ctx.call_id
            return f"edit-{step_idx}"

    class _LowerGate:
        execution_mode = "in_process"

        @staticmethod
        def run(request, ctx):
            del ctx
            return Decision(
                request.candidate_val.metrics["score"] < request.parent_val.metrics["score"],
                "lower is better",
            )

    novelty = NoveltyAndMinibatchGuard(similarity_threshold=0.9, sample_size=1, min_gain=0.0, syntax_check=True)
    ops = {
        "select": GreedyBest(),
        "rollout": lambda req, ctx: RolloutPlan(task_ids=req.task_ids),
        "diagnose": lambda req, ctx: EditTask(focus_paths=("prompts/main.md",), instruction="refine"),
        "optimize": _DistinctSingleFileEditor(),
        "filter": [ResourceGuard(), novelty],
        "gate": _LowerGate(),
    }

    # Simulate step 0 completing and crashing before step 1 by running 1 step first.
    orch1 = OrthogonalSixStageOrchestrator({"max_steps": 1})
    orch1.run(rt, root.snapshot_id, ops)
    assert len(edit_calls) == 1
    step0_id = [
        r.snapshot_id
        for r in rt.state.records(tiers=("retained", "scratch"))
        if r.snapshot_id != root.snapshot_id
    ][0]
    assert rt.state.record(step0_id).tier == "retained"
    # Recreate RunState and OrchestrationRuntime over same Archive/Journal to simulate mid-run resume.
    kernel.run_state = RunState(
        archive=kernel.archive,
        journal=kernel.journal,
        snapshots=kernel.snapshots,
        scope=kernel.scope,
    )
    resumed_rt = OrchestrationRuntime(kernel)
    # Run 2 steps without config["direction"]: step 0 must NOT re-execute edit, step 1 must pass novelty.
    orch2 = OrthogonalSixStageOrchestrator({"max_steps": 2})
    final = orch2.run(resumed_rt, root.snapshot_id, ops)
    assert len(edit_calls) == 2
    step1_id = [
        r.snapshot_id
        for r in resumed_rt.state.records(tiers=("retained",))
        if r.snapshot_id not in {root.snapshot_id, step0_id}
    ][0]
    assert scores[step1_id] == 0.3
    assert final["selected_snapshot_id"] == step1_id
    # Verify exact duplicate diff triggers abort_proposal directly.
    dup_view = resumed_rt.state.view(step0_id)
    dup_diff = resumed_rt.state.diff(step0_id, against=root.snapshot_id)
    fake_cand = type("FakeCand", (), {"snapshot_id": "dup-copy", "files": dup_view.files})()
    dup_res = novelty.run(
        FilterInput(parent=resumed_rt.state.view(root.snapshot_id), candidate=fake_cand, diff=dup_diff),
        OperatorContext(call_id="flt-dup", config={}, state=resumed_rt.state.view_for("filter")),
    )
    assert dup_res.accepted is False
    assert dup_res.action == "abort_proposal"


@pytest.mark.unit
def test_six_stage_incomplete_val_not_recorded_and_baseline_budget_exhausted(tmp_path: Path):
    from corsi.kernel.runtime import Kernel

    kernel, rt, root = _seed_stub_runtime(tmp_path / "inc")

    # 1) Kernel._evaluate must NOT write ValScore when complete=False.
    fake_self = object.__new__(Kernel)
    fake_self.config = {"evaluation_options": {}}

    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _DummyCoord:
        @staticmethod
        def logical_call(*args, **kwargs):
            del args, kwargs
            return _DummyCtx()

    recorded: list = []
    fake_self.coordinator = _DummyCoord()
    fake_self._drive_evaluations = lambda reqs, limit: [
        {"evaluation_id": reqs[0]["evaluation_id"], "snapshot_id": root.snapshot_id, "split": "val",
         "complete": False, "metrics": {"score": 99.0}, "items": []}
    ]
    fake_self._record_val_score = recorded.append
    fake_self._evaluate("v-inc", root.snapshot_id, "val")
    assert recorded == []

    # 2) six_stage._evaluate_and_retain rejects incomplete val report without invoking gate.
    kernel.evaluate = lambda eval_id, snap_id, split, *a, **kw: {
        "evaluation_id": eval_id,
        "snapshot_id": snap_id,
        "split": split,
        "complete": False,
        "metrics": {"score": 99.0},
    }
    gate_called = []
    retained = OrthogonalSixStageOrchestrator._evaluate_and_retain(
        rt,
        {"gate": lambda req, ctx: gate_called.append(True) or Decision(True, "ok")},
        step=0,
        cand_id=root.snapshot_id,
        parents=(root.snapshot_id,),
    )
    assert retained is False
    assert gate_called == []

    # 3) BudgetExhausted during baseline exits gracefully instead of crashing.
    b_kernel, b_rt, b_root = _seed_stub_runtime(tmp_path / "base-bud")

    def _raise_base(*args, **kwargs):
        del args, kwargs
        raise BudgetExhausted("token_limit")

    b_kernel.evaluate = _raise_base
    res = OrthogonalSixStageOrchestrator({"max_steps": 1}).run(b_rt, b_root.snapshot_id, {})
    assert res["complete"] is False
    assert res["reason"] == "token_limit"
    assert res["selected_snapshot_id"] == b_root.snapshot_id


@pytest.mark.unit
def test_list_filter_config_slot_state_sampler_seed_and_plan_format_guard(tmp_path: Path):
    from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler

    kernel, rt, root = _seed_stub_runtime(tmp_path / "flt")
    seen_configs: list[dict] = []

    class _StatefulDecision(Decision):
        def __init__(self, accepted: bool, reason: str, next_slot_state: dict):
            super().__init__(accepted, reason)
            self.next_slot_state = next_slot_state

    class _ConfigFilterA:
        slot = "cfg_flt_a"
        execution_mode = "in_process"

        @staticmethod
        def run(request, ctx):
            del request
            seen_configs.append(dict(ctx.config))
            return _StatefulDecision(True, "ok", {"seen": 1})

    kernel.operators = {
        "filter": [
            {"config": {"required_entries": {"solver.py": True}, "threshold": 0.7}},
            {"config": {"tag": "second"}},
        ]
    }
    captured_second_cfg: list[dict] = []

    class _ConfigFilterB:
        slot = "cfg_flt_b"
        execution_mode = "in_process"

        @staticmethod
        def run(request, ctx):
            del request
            captured_second_cfg.append(dict(ctx.config))
            return Decision(True, "ok")

    flt_req = FilterInput(
        parent=rt.state.view(root.snapshot_id),
        candidate=rt.state.view(root.snapshot_id),
        diff=rt.state.diff(root.snapshot_id, against=root.snapshot_id),
    )
    res = rt.compute(
        "flt-seq",
        [_ConfigFilterA(), _ConfigFilterB()],
        request=flt_req,
        target_snapshot_id=root.snapshot_id,
    )
    assert res.accepted is True
    assert seen_configs[0]["threshold"] == 0.7
    assert "required_entries" not in seen_configs[0]
    assert kernel.run_state.load_slot_state("cfg_flt_a") == {"seen": 1}
    assert captured_second_cfg[0]["tag"] == "second"

    # FullOrRandomSampler gets distinct deterministic seeds across steps.
    sampler_seeds: list[int] = []

    class _SeedSpySampler(FullOrRandomSampler):
        def run(self, request, ctx):
            sampler_seeds.append(ctx.config["seed"])
            return super().run(request, ctx)

    spy = _SeedSpySampler(sample_size=1)
    rt.compute("s0:plan", spy, request=RolloutPlan(task_ids=("t1", "t2")), slot="rollout")
    rt.compute("s1:plan", spy, request=RolloutPlan(task_ids=("t1", "t2")), slot="rollout")
    assert len(sampler_seeds) == 2 and sampler_seeds[0] != sampler_seeds[1]

    # Removing required_plan_format allows pairing raw_passthrough Diagnose with opro_text Optimize.
    cross_dir = tmp_path / "cross_plan_format"
    cross_dir.mkdir(parents=True, exist_ok=True)
    cross_cfg = make_config(cross_dir)
    cross_cfg["orchestrator"]["operators"]["diagnose"] = {"use": "raw_passthrough"}
    cross_cfg["orchestrator"]["operators"]["optimize"] = {
        "use": "opro_text",
        "config": {"objective": "improve score"},
    }
    normalized_cross = normalize_recipe(cross_cfg, base_dir=cross_dir)
    assert normalized_cross.config["orchestrator"]["operators"]["optimize"]["name"] == "OPROTextOptimizer"


class _ReadonlyAuditOp:
    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process"]] = "in_process"
    required_capabilities: ClassVar[tuple[str, ...]] = ()

    @staticmethod
    def run(request, ctx):
        del request, ctx
        return Decision(True, "ok")


@pytest.mark.unit
def test_search_reexport_incomplete_minimize_val_direction_reuse_timeout_and_caps(tmp_path: Path):
    import subprocess
    import sys
    from unittest.mock import patch

    from corsi.kernel.recipe import validate_orthogonal_bindings
    from corsi.kernel.scheduling.stream import WorkStream
    from corsi.orchestration.search import lineage_tree

    # P0: WorkStream lives in kernel.scheduling.stream; search_stream is deleted;
    # search.queries stays free of runtime/kernel/substrate imports.
    assert WorkStream is not None and callable(lineage_tree)
    with pytest.raises(ImportError):
        __import__("corsi.orchestration.search_stream")
    probe_import = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, corsi.kernel.scheduling.stream, corsi.orchestration.search.queries; "
                "bad = [m for m in sys.modules if m.startswith(('corsi.orchestration.runtime', "
                "'corsi.kernel', 'corsi.substrate')) and not m.startswith('corsi.kernel.scheduling') "
                "and not m.startswith('corsi.kernel.dispatch') and not m.startswith('corsi.substrate')]; "
                "import corsi.orchestration.search.queries as q; "
                "assert not any(m.startswith('corsi.orchestration.runtime') for m in sys.modules)"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe_import.returncode == 0
    probe_queries = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, corsi.orchestration.search.queries; "
                "bad = [m for m in sys.modules if m.startswith(('corsi.orchestration.runtime', "
                "'corsi.kernel', 'corsi.substrate'))]; "
                "assert not bad, bad"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe_queries.returncode == 0
    probe_stream = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, corsi.kernel.scheduling.stream; "
                "bad = [m for m in sys.modules if m.startswith('corsi.orchestration')]; "
                "assert not bad, bad"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe_stream.returncode == 0

    # P1-1: run_select_final_on_val skips incomplete/metric-less Val even in minimize mode.
    val_kernel, val_rt, val_root = _seed_stub_runtime(tmp_path / "min-incomplete", direction="minimize")
    val_kernel.config["primary_metric"] = "loss"
    val_kernel.run_state.record_scratch(
        "sc-bad",
        "broken-cand",
        base_snapshot_id=val_root.snapshot_id,
        origin_parent_id=val_root.snapshot_id,
        step_key="k-bad",
    )
    val_kernel.run_state.retain("ret-bad", "broken-cand", parents=(val_root.snapshot_id,))
    val_kernel.run_state.record_val_score(
        "v-root",
        ValScore(
            snapshot_id=val_root.snapshot_id,
            evaluation_id="ev-root",
            conditions_id="c1",
            metrics={"loss": 0.5},
        ),
    )

    def _incomplete_val_eval(evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt, task_ids, options
        return {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": False,
            "metrics": {},
        }

    val_kernel.evaluate = _incomplete_val_eval
    selected = val_rt.select_final_on_val(
        "final-min",
        root=val_root.snapshot_id,
        candidates=["broken-cand"],
        direction="minimize",
    )
    assert selected["selected_snapshot_id"] == val_root.snapshot_id
    assert selected["score"] == 0.5

    # P1-2: six_stage normalize_config / normalize_recipe accept direction='minimize' and reject invalid values.
    dir_ok = tmp_path / "dir-ok"
    dir_ok.mkdir(parents=True, exist_ok=True)
    cfg_dir = _make_six_stage_config(dir_ok, max_attempts=1)
    cfg_dir["orchestrator"]["config"]["direction"] = "minimize"
    recipe_dir = normalize_recipe(cfg_dir, base_dir=dir_ok)
    assert recipe_dir.config["orchestrator"]["config"]["direction"] == "minimize"

    dir_bad = tmp_path / "dir-bad"
    dir_bad.mkdir(parents=True, exist_ok=True)
    cfg_bad = _make_six_stage_config(dir_bad, max_attempts=1)
    cfg_bad["orchestrator"]["config"]["direction"] = "sideways"
    with pytest.raises(RecipeError, match="direction"):
        normalize_recipe(cfg_bad, base_dir=dir_bad)

    # P2-1: run_rollout does not copy snapA's reused report onto snapB.
    r_kernel, r_rt, snap_a = _seed_stub_runtime(tmp_path / "reuse-multi")
    r_kernel.run_state.record_scratch(
        "sc-b",
        "snap-b",
        base_snapshot_id=snap_a.snapshot_id,
        origin_parent_id=snap_a.snapshot_id,
        step_key="k-b",
    )
    saved_a = {
        "kind": "report",
        "report": {
            "run_id": r_kernel.archive.run_id,
            "evaluation_id": "prev-a",
            "snapshot_id": snap_a.snapshot_id,
            "split": "train",
            "complete": True,
            "metrics": {"score": 0.9},
            "conditions": {"primary_metric": "score"},
            "items": [{"task_id": "t1", "scores": {"score": 0.9}}],
        },
    }
    eval_snaps: list[str] = []

    def _roll_eval(evaluation_id, snapshot_id, split, attempt=None, task_ids=None, **options):
        del attempt, task_ids, options
        eval_snaps.append(snapshot_id)
        return {
            "evaluation_id": evaluation_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": 0.1},
            "conditions": {"primary_metric": "score"},
            "items": [{"task_id": "t1", "scores": {"score": 0.1}}],
        }

    r_kernel.evaluate = _roll_eval
    with patch(
        "corsi.kernel.evaluation.evaluation_records.EvaluationRecorder.load",
        side_effect=lambda eid: [saved_a] if eid == "prev-a" else [],
    ):
        r_rt.rollout(
            "multi-reuse",
            (snap_a.snapshot_id, "snap-b"),
            plan=RolloutPlan(task_ids=("t1",), reuse_result_id="prev-a"),
        )
    assert eval_snaps == ["snap-b"]
    assert r_kernel.run_state.record(snap_a.snapshot_id).train_metrics == {"score": 0.9}
    assert r_kernel.run_state.record("snap-b").train_metrics == {"score": 0.1}

    # P2-2: List [filter] enforces real OS subprocess timeout identically to single filter.
    t_kernel, t_rt, t_root = _seed_stub_runtime(tmp_path / "list-timeout")
    t_kernel.hooks = GovernanceHooks(default_timeout=1.5)

    flt_req = FilterInput(
        parent=t_rt.state.view(t_root.snapshot_id),
        candidate=t_rt.state.view(t_root.snapshot_id),
        diff=t_rt.state.diff(t_root.snapshot_id, against=t_root.snapshot_id),
    )
    with pytest.raises(TimeoutError):
        t_rt.compute("list-slow", [_SlowSubprocessFilter()], request=flt_req, target_snapshot_id=t_root.snapshot_id)

    # P2-3: Unified capability calculation accepts worker_edit, max_attempts=0 model, and readonly no-cap op.
    assert (
        validate_orthogonal_bindings(
            {"optimize": {"use": "native_agent", "required_capabilities": ("worker_edit",)}},
            worker_present=True,
            trainer_present=False,
        )
        == []
    )
    assert (
        validate_orthogonal_bindings(
            {"optimize": {"use": "opro_text", "required_capabilities": ("model",)}},
            worker_present=False,
            trainer_present=False,
            allow_unused_optimize_model=True,
        )
        == []
    )
    hq_dir = tmp_path / "hq"
    hq_dir.mkdir(parents=True, exist_ok=True)
    cfg_hq = _make_six_stage_config(
        hq_dir,
        max_attempts=1,
        extra_roles={"history_auditor": {"module": __name__, "name": "_ReadonlyAuditOp"}},
    )
    recipe_hq = normalize_recipe(cfg_hq, base_dir=hq_dir)
    assert "history_auditor" in recipe_hq.config["orchestrator"]["operators"]


@pytest.mark.unit
def test_composite_six_stage_scoped_runtime_e2e(tmp_path: Path):
    """CompositeOrchestrator runs six_stage sub-loops via ScopedRuntime with narrowed ScopeSpec."""
    proj = tmp_path / "comp_six"
    proj.mkdir(parents=True, exist_ok=True)
    config = make_config(proj)
    config["scope"] = {"editable": ["solver.py"], "readonly": [], "no_access": []}
    config["loop"]["max_attempts"] = 2
    config["loop"]["budget"]["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")
    config["orchestrator"]["use"] = "composite"
    config["orchestrator"]["config"] = {
        "mode": "sequence",
        "outer_rounds": 1,
        "stages": [
            {
                "id": "stage_h",
                "phase": "harness",
                "sub_orchestrator": "six_stage",
                "sub_config": {"max_steps": 1, "max_repairs": 1},
                "loop": {"max_attempts": 1},
                "scope": {"editable": ["solver.py"]},
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_PhaseTagEditor",
                        "config": {"target_path": "solver.py", "marker": "h_pass"},
                    }
                },
            },
            {
                "id": "stage_m",
                "phase": "model",
                "sub_orchestrator": "six_stage",
                "sub_config": {"max_steps": 1, "max_repairs": 1},
                "loop": {"max_attempts": 1},
                "scope": {"editable": ["solver.py"]},
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_PhaseTagEditor",
                        "config": {"target_path": "solver.py", "marker": "m_pass"},
                    }
                },
            },
        ],
    }
    config["orchestrator"]["operators"]["optimize"] = {
        "module": __name__,
        "name": "_NoOpEditor",
    }
    config["orchestrator"]["operators"]["filter"] = {"use": "resource_guard"}
    recipe = normalize_recipe(config, base_dir=proj)
    run_dir = tmp_path / "run-comp-six"
    with create_run(recipe, run_dir=run_dir) as prepared:
        outcome = prepared.run()
        assert outcome["status"] == "stopped"
        assert len(outcome["versions"]) >= 1
        snap = prepared._kernel.snapshots.load(outcome["versions"][-1])
        assert b"h_pass:harness" in snap.files["solver.py"].content or b"m_pass:model" in snap.files["solver.py"].content
    with resume_run(run_dir) as resumed:
        resumed_outcome = resumed.run()
        assert resumed_outcome["status"] == "stopped"
        assert resumed_outcome["versions"] == outcome["versions"]


@pytest.mark.unit
def test_gate_contracts_minimize_and_greedy_best_no_unrelated_fallback(tmp_path: Path):
    from corsi.contracts.interfaces import GateOperator
    from corsi.contracts.validation import OperatorConfigurationError
    from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate

    class _LegacyDecideGate(GateOperator):
        def decide(self, candidate_val, parent_val, ctx):
            metric = ctx.config["primary_metric"]
            ok = candidate_val["metrics"][metric] > parent_val["metrics"][metric]
            return Decision(ok, "legacy-bridge")

    kernel, _rt, root = _seed_stub_runtime(tmp_path)
    gate_ctx = OperatorContext(
        call_id="g-bridge",
        config={"primary_metric": "score", "direction": "maximize"},
        state=kernel.run_state.view_for("gate"),
    )
    bridge = _LegacyDecideGate()
    ok_res = bridge.run(
        GateInput(
            candidate_val=ValScore(snapshot_id="s1", evaluation_id="e1", conditions_id="c1", metrics={"score": 0.8}),
            parent_val=ValScore(snapshot_id="r0", evaluation_id="e0", conditions_id="c1", metrics={"score": 0.5}),
        ),
        gate_ctx,
    )
    assert ok_res.accepted is True and ok_res.reason == "legacy-bridge"
    with pytest.raises(InvalidEvaluationResult, match="conditions_id"):
        bridge.run(
            GateInput(
                candidate_val=ValScore(snapshot_id="s1", evaluation_id="e1", conditions_id="c1", metrics={"score": 0.8}),
                parent_val=ValScore(snapshot_id="r0", evaluation_id="e0", conditions_id="c2", metrics={"score": 0.5}),
            ),
            gate_ctx,
        )

    hc = SimpleHillclimbGate(strict=False)
    min_ctx = OperatorContext(
        call_id="g-min",
        config={"primary_metric": "loss", "direction": "minimize"},
        state=kernel.run_state.view_for("gate"),
    )
    assert hc.run(
        GateInput(
            candidate_val=ValScore(snapshot_id="s1", evaluation_id="e1", conditions_id="c1", metrics={"loss": 0.2}),
            parent_val=ValScore(snapshot_id="r0", evaluation_id="e0", conditions_id="c1", metrics={"loss": 0.5}),
        ),
        min_ctx,
    ).accepted is True
    with pytest.raises(OperatorConfigurationError):
        hc.run(
            GateInput(
                candidate_val=ValScore(
                    snapshot_id="s1",
                    evaluation_id="e1",
                    conditions_id="c1",
                    metrics={"loss": float("nan")},
                ),
                parent_val=ValScore(snapshot_id="r0", evaluation_id="e0", conditions_id="c1", metrics={"loss": 0.5}),
            ),
            min_ctx,
        )

    rc = RetentionCostGate(
        cost_metric="cost",
        success_threshold=0.5,
        min_retention=1.0,
        min_gain=0.0,
        max_cost=5.0,
    )
    with pytest.raises(InvalidOperatorOutput, match="nonnegative"):
        rc.run(
            GateInput(
                candidate_val=ValScore(
                    snapshot_id="s1",
                    evaluation_id="e1",
                    conditions_id="c1",
                    metrics={"loss": 0.2, "cost": -1.0},
                ),
                parent_val=ValScore(
                    snapshot_id="r0",
                    evaluation_id="e0",
                    conditions_id="c1",
                    metrics={"loss": 0.5, "cost": 1.0},
                ),
            ),
            min_ctx,
        )

    # GreedyBest with primary_metric must not fall back to unrelated metrics when missing.
    kernel.run_state.record_scratch(
        "sc1",
        "s1",
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="k1",
    )
    kernel.run_state.retain("ret1", "s1", parents=(root.snapshot_id,))
    kernel.run_state.record_val_score(
        "v0",
        ValScore(
            snapshot_id=root.snapshot_id,
            evaluation_id="v0",
            conditions_id="c1",
            metrics={"score": 0.5, "other": 0.1},
        ),
    )
    kernel.run_state.record_val_score(
        "v1",
        ValScore(snapshot_id="s1", evaluation_id="v1", conditions_id="c1", metrics={"other": 99.0}),
    )
    sel_ctx = OperatorContext(
        call_id="sel-missing",
        config={"primary_metric": "score", "direction": "maximize"},
        state=kernel.run_state.view_for("select"),
    )
    assert GreedyBest().run(None, sel_ctx).parent_id == root.snapshot_id


@pytest.mark.unit
def test_composite_six_stage_preserves_selected_eval_and_tracks_observe_step(tmp_path: Path):
    """When stage 2 keeps stage 1's snapshot, selected_evaluation and observe_step stay consistent."""
    proj = tmp_path / "comp_keep"
    proj.mkdir(parents=True, exist_ok=True)
    config = make_config(proj)
    config["scope"] = {"editable": ["solver.py"], "readonly": [], "no_access": []}
    config["loop"]["max_attempts"] = 2
    config["loop"]["budget"]["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")
    config["orchestrator"]["use"] = "composite"
    config["orchestrator"]["config"] = {
        "mode": "sequence",
        "outer_rounds": 1,
        "stages": [
            {
                "id": "stage_a",
                "phase": "harness",
                "sub_orchestrator": "six_stage",
                "sub_config": {"max_steps": 1, "max_repairs": 1},
                "loop": {"max_attempts": 1},
                "scope": {"editable": ["solver.py"]},
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_PhaseTagEditor",
                        "config": {"target_path": "solver.py", "marker": "keep_me"},
                    }
                },
            },
            {
                "id": "stage_b",
                "phase": "model",
                "sub_orchestrator": "six_stage",
                "sub_config": {"max_steps": 1, "max_repairs": 1},
                "loop": {"max_attempts": 1},
                "scope": {"editable": ["solver.py"]},
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_NoOpEditor",
                    }
                },
            },
        ],
    }
    config["orchestrator"]["operators"]["optimize"] = {"module": __name__, "name": "_NoOpEditor"}
    config["orchestrator"]["operators"]["filter"] = {"use": "resource_guard"}
    recipe = normalize_recipe(config, base_dir=proj)
    run_dir = tmp_path / "run-comp-keep"
    with create_run(recipe, run_dir=run_dir) as prepared:
        outcome = prepared.run()
        assert outcome["status"] == "stopped"
        assert outcome["selected_version"] is not None
        assert outcome["selected_evaluation"] is not None
