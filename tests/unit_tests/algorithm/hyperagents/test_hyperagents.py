# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for HyperAgents (DGM-H) configuration, dynamic-midpoint selection and meta diagnosis."""

import json
import math
import random
from types import SimpleNamespace

import pytest

from corsi.algorithm.hyperagents.config import normalize_config, prepare, staged_task_subsets
from corsi.algorithm.hyperagents.operators import (
    HyperAgentsMetaDiagnose,
    HyperAgentsParentSelector,
    adjusted_score,
    child_penalty,
    choose_parent,
    parent_weights,
)
from corsi.contracts.models import OperatorContext, ScopeView, VersionSummary
from corsi.substrate.configuration import ConfigurationError

pytestmark = pytest.mark.unit


def test_config_validation_and_staged_splits():
    cfg = normalize_config({})
    assert cfg["parent_selection"] == "score_child_prop"
    assert cfg["parent_score_split"] == "val"
    assert cfg["child_penalty_mode"] == "exp_cubic"
    assert cfg["meta_agent_paths"] == ["prompts/meta_agent.md"]

    staged, extra, frac = staged_task_subsets(
        [f"t-{i}" for i in range(10)], normalize_config({"staged_eval_samples": 4})
    )
    assert staged == ("t-0", "t-1", "t-2", "t-3")
    assert extra == ("t-4", "t-5", "t-6", "t-7", "t-8", "t-9")
    assert math.isclose(frac, 0.4)

    full_only, no_extra, full_frac = staged_task_subsets(
        [f"t-{i}" for i in range(10)], normalize_config({"skip_staged_eval": True, "staged_eval_samples": 4})
    )
    assert len(full_only) == 10
    assert no_extra == ()
    assert full_frac == 1.0

    with pytest.raises(ConfigurationError):
        normalize_config({"parent_selection": "invalid"})
    with pytest.raises(ConfigurationError):
        normalize_config({"parent_score_split": "test"})
    with pytest.raises(ConfigurationError):
        normalize_config({"child_penalty_mode": "unknown"})
    with pytest.raises(ConfigurationError):
        normalize_config({"run_baseline": "unknown"})
    with pytest.raises(ConfigurationError):
        normalize_config({"meta_agent_paths": []})
    with pytest.raises(ValueError, match="Train and Validation"):
        prepare({}, tasks=[SimpleNamespace(split="train")])


def test_adjusted_score_and_child_penalty():
    assert adjusted_score({"score": 0.8, "run_full_eval": True, "staged_eval_frac": 0.2}) == pytest.approx(0.8)
    assert adjusted_score({"score": 0.8, "run_full_eval": False, "staged_eval_frac": 0.25}) == pytest.approx(0.2)
    assert adjusted_score(
        {"score": 0.2, "val_score": 0.9, "val_full_eval": True, "run_full_eval": False, "staged_eval_frac": 0.25},
        score_split="val",
    ) == pytest.approx(0.9)
    assert adjusted_score({"score": None, "run_full_eval": True}) is None

    assert child_penalty(0, mode="exp_cubic") == pytest.approx(1.0)
    assert child_penalty(8, mode="exp_cubic") == pytest.approx(math.exp(-1.0))
    assert child_penalty(3, mode="inverse") == pytest.approx(0.25)


def test_dynamic_midpoint_parent_selection_and_determinism():
    archive = [
        {"snapshot_id": "root", "score": 0.2, "children_count": 6, "valid_parent": True, "run_full_eval": True},
        {"snapshot_id": "v1", "score": 0.9, "children_count": 0, "valid_parent": True, "run_full_eval": True},
        {"snapshot_id": "v2", "score": 0.8, "children_count": 0, "valid_parent": False, "run_full_eval": True},
        {
            "snapshot_id": "v3",
            "score": 0.8,
            "children_count": 0,
            "valid_parent": True,
            "run_full_eval": False,
            "staged_eval_frac": 0.25,
        },
    ]
    assert choose_parent(archive, method="best") == "v1"
    assert choose_parent(archive, method="latest") == "v3"

    # Weights exclude invalid v2; v3 is adjusted to 0.2, so v1 has highest weight
    w = parent_weights(archive, "score_child_prop", top_k_midpoint=3, child_penalty_mode="exp_cubic")
    assert len(w) == 3
    assert w[1] > w[0]
    assert w[1] > w[2]

    # Deterministic sampling under same seed
    pick_a = [choose_parent(archive, method="score_child_prop", rng=random.Random(123)) for _ in range(5)]
    pick_b = [choose_parent(archive, method="score_child_prop", rng=random.Random(123)) for _ in range(5)]
    assert pick_a == pick_b

    # All invalid falls back to archive[0]
    all_invalid = [dict(node, valid_parent=False) for node in archive]
    assert choose_parent(all_invalid, method="best") == "root"


def test_parent_selector_operator():
    selector = HyperAgentsParentSelector(method="best", seed=7)
    versions = [
        VersionSummary(snapshot_id="root", val_score=0.2),
        VersionSummary(snapshot_id="v1", val_score=0.75),
    ]
    history = [SimpleNamespace(attempt="attempt-0", parent_id="root", candidate_id="v1", status="promoted")]
    ctx = OperatorContext(call_id="attempt-1")
    selection = selector.select(versions, history, ctx)
    assert selection.parent_id == "v1"


def test_meta_diagnose_uses_evolved_meta_strategy_and_baselines():
    recorded = []
    prompts_seen = []

    def fake_ask(prompt):
        prompts_seen.append(prompt)
        return "```json\n" + json.dumps(
            dict(
                analysis="Analyzed archive trends.",
                task_agent_plan="Improve task reasoning.",
                meta_agent_plan="Add persistent failure memory to prompts/meta_agent.md.",
                implementation_plan="Update prompts/system.md and prompts/meta_agent.md.",
            )
        ) + "\n```"

    parent = ScopeView(
        snapshot_id="v1",
        files={
            "prompts/system.md": b"Solve task carefully.",
            "prompts/meta_agent.md": b"EVOLVED_META_STRATEGY_V1: track failure clusters.",
        },
    )
    rollout = {
        "items": [{"task_id": "t1", "status": "graded", "scores": {"score": 0.0}}],
        "inputs": {"t1": {"question": "2+2?"}},
    }

    from corsi.contracts.models import DiagnoseInput

    # Full DGM-H mode reads evolved meta strategy from parent
    ctx = SimpleNamespace(
        config=dict(
            gen_id=2,
            iterations_left=8,
            repo_path="./",
        ),
        llm=SimpleNamespace(ask=fake_ask),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    diagnoser = HyperAgentsMetaDiagnose()
    req = DiagnoseInput(
        parent=parent,
        rollout=rollout,
        stage_notes=dict(
            meta_agent_paths=("prompts/meta_agent.md",),
            archive_summary=({"gen_id": "initial", "snapshot_id": "root", "train_score": 0.2},),
        ),
    )
    report = diagnoser.run(req, ctx)
    assert "EVOLVED_META_STRATEGY_V1" in prompts_seen[-1]
    assert "Remaining Evolution Iterations (`iterations_left`): 8" in prompts_seen[-1]
    assert "Meta Agent Plan" in report.plan

    # no_selfimprove mode fixes strategy to root and strips meta_agent_plan
    ctx_fixed = SimpleNamespace(
        config=dict(
            gen_id=2,
            iterations_left=8,
            run_baseline="no_selfimprove",
            repo_path="./",
        ),
        llm=SimpleNamespace(ask=fake_ask),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    req_fixed = DiagnoseInput(
        parent=parent,
        rollout=rollout,
        stage_notes=dict(
            meta_agent_paths=("prompts/meta_agent.md",),
            fixed_meta_files={"prompts/meta_agent.md": "ROOT_INITIAL_META_ONLY"},
            archive_summary=(),
        ),
    )
    report_fixed = diagnoser.run(req_fixed, ctx_fixed)
    assert "ROOT_INITIAL_META_ONLY" in prompts_seen[-1]
    assert "EVOLVED_META_STRATEGY_V1" not in prompts_seen[-1]
    assert "Meta Agent Plan" not in report_fixed.plan

    # reset_meta_agent=True on gen_id=1 ignores seeded meta file and falls back to initial instruction
    ctx_reset = SimpleNamespace(
        config=dict(
            gen_id=1,
            iterations_left=9,
            reset_meta_agent=True,
            reset_task_agent=True,
            repo_path="./",
        ),
        llm=SimpleNamespace(ask=fake_ask),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    req_reset = DiagnoseInput(
        parent=parent,
        rollout=rollout,
        stage_notes=dict(
            meta_agent_paths=("prompts/meta_agent.md",),
            archive_summary=(),
        ),
    )
    diagnoser.run(req_reset, ctx_reset)
    assert "Modify any part of the codebase at `./`." in prompts_seen[-1]
    assert "reset_task_agent" in prompts_seen[-1]


def test_hyperagents_experiment_yaml_configures_via_native_methods():
    import yaml

    from corsi.application.experiment import load_experiment
    from corsi.application.native_methods import configure

    raw = load_experiment(
        "hyperagents.yaml",
        content=yaml.safe_dump(
            {
                "name": "liteagent-searchqa-hyperagents",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "hyperagents", "config": {"parent_selection": "score_child_prop"}},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ).encode("utf-8"),
    )["config"]
    ops = configure(raw)
    assert ops is not None
    assert raw["orchestrator"]["use"] == "hyperagents"
    assert raw["orchestrator"]["config"]["parent_selection"] == "score_child_prop"


def test_hyperagents_hook_config_validation():
    cfg = normalize_config(
        {
            "edit_select_parent": True,
            "select_parent_entrypoint": "./select_next_parent.py",
            "sandbox_hook_timeout": 5.0,
            "optimize_option": "both",
            "ensemble_entrypoint": "./ensemble.py",
            "ensemble_max_members": 4,
        }
    )
    assert cfg["edit_select_parent"] is True
    assert cfg["select_parent_entrypoint"] == "select_next_parent.py"
    assert cfg["optimize_option"] == "both"
    assert cfg["ensemble_entrypoint"] == "ensemble.py"
    assert cfg["ensemble_max_members"] == 4

    with pytest.raises(ConfigurationError, match="optimize_option"):
        normalize_config({"optimize_option": "invalid"})
    with pytest.raises(ConfigurationError, match="edit_select_parent"):
        normalize_config({"edit_select_parent": "yes"})
    with pytest.raises(ConfigurationError, match="sandbox_hook_timeout"):
        normalize_config({"sandbox_hook_timeout": 0})
    with pytest.raises(ConfigurationError, match="ensemble_max_members"):
        normalize_config({"ensemble_max_members": 0})


def test_hyperagents_select_parent_hook_fallback_and_budget_propagation():
    from corsi.algorithm.hyperagents.orchestrator import _select_parent_with_hook
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    archive = [
        {"snapshot_id": "root", "parent_id": None, "gen_id": 0, "score": 0.5, "val_score": 0.5, "valid_parent": True}
    ]
    cfg = normalize_config({"edit_select_parent": True, "select_parent_entrypoint": "select_next_parent.py"})

    class RuntimeWithError:
        def __init__(self, exc):
            self.exc = exc

        def view(self, snap_id):
            return SimpleNamespace(files={"select_next_parent.py": b"def select_next_parent(p): return 'root'"})

        def run_sandbox_hook(self, *args, **kwargs):
            raise self.exc

    picked, fallback, reason = _select_parent_with_hook(
        RuntimeWithError(ValueError("invalid path")), archive, cfg, gen=0, selection_method="best", rng=random.Random(1)
    )
    assert picked == "root" and fallback is True and "ValueError" in reason

    with pytest.raises(BudgetExhausted):
        _select_parent_with_hook(
            RuntimeWithError(BudgetExhausted("limit")),
            archive,
            cfg,
            gen=0,
            selection_method="best",
            rng=random.Random(1),
        )

