# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated AHE manifest filter, capability wiring, and recipe binding tests."""

from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.ahe.operators.filter.ahe_manifest_filter import AHEManifestFilter
from corsi.algorithm.ahe.orchestrator import _filter_inputs
from corsi.application.experiment import load_experiment, plan_experiment
from corsi.contracts.models import FileChange, OperatorContext, ScopeSpec, ScopeView
from corsi.harness.registry import harness
from corsi.kernel.recipe import normalize_recipe
from tests.unit_tests.harness.jiuwenswarm.planning_fixtures import _native
from tests.unit_tests.run.experiment_configurations import write_config

pytestmark = pytest.mark.unit


def _declared(path):
    return dict(path=path, predicted_fix_tasks=[], risk_tasks=[])


@pytest.mark.parametrize(
    "rows,source,expect",
    [
        ([_declared("solver.py")], b"x = 2", None),
        ([_declared("other.py")], b"x = 2", "paths differ"),
        ([_declared("../solver.py")], b"x = 2", "invalid change path"),
    ],
)
def test_resource_and_manifest_checks(rows, source, expect):
    parent = ScopeView("p", {"solver.py": b"x = 1"})
    candidate = ScopeView("c", {"solver.py": source})
    ctx = OperatorContext(
        call_id="filter",
        state=SimpleNamespace(scope_spec=ScopeSpec(("solver.py",))),
    )
    manifest_inputs = _filter_inputs({"manifest": {"changes": rows}})
    verdict = AHEManifestFilter().check(
        parent,
        candidate,
        (FileChange("solver.py", "modified"),),
        {},
        ctx,
        candidate_values=dict(candidate.files),
        reference_values=(dict(parent.files),),
        declared_paths=manifest_inputs["declared_paths"],
    )
    assert verdict.accepted is (expect is None)
    if expect is not None:
        assert expect in verdict.reason


def test_jiuwen_ahe_rejects_retired_evolution_agent_field(tmp_path):
    path = tmp_path / "invalid.yaml"
    write_config(path, method="ahe", harness="jiuwenswarm", dataset="sampled")
    doc = yaml.safe_load(path.read_text())
    doc["evolution"] = dict(agent=dict(backend="command", command="unused-editor", args=["{prompt_file}"]))
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="experiment\\.evolution"):
        load_experiment(path)


def test_jiuwen_ahe_accepts_shared_nullable_budget_without_expanding_permissions(tmp_path, monkeypatch):
    _native(tmp_path, monkeypatch)
    path = tmp_path / "ahe.yaml"
    write_config(path, method="ahe", harness="jiuwenswarm", dataset="sampled")
    plan = plan_experiment(path, tmp_path / "not-created")
    config, recipe = plan["resolved"]["config"], plan["recipe"]
    assert config["orchestrator"]["config"].get("edit_budget") is None
    assert "max_steps" not in config["orchestrator"]["config"]
    assert config["loop"]["max_attempts"] == 5
    assert config["orchestrator"]["config"]["debugger_max_tasks"] == 10
    assert recipe["orchestrator"]["use"] == "ahe"
    assert recipe["orchestrator"]["operators"]["optimize"]["workspace"]["max_operations"] is None
    assert recipe["scope"] == dict(
        editable=["agent.yaml", "prompts/**", "skills/**"],
        readonly=[],
        no_access=list(harness("jiuwenswarm").no_access),
    )
    worker = recipe["worker"]["client"]
    assert worker["name"] == "AgentClient" and worker["config"]["backend"] == "liteagent"
    assert worker["config"]["edit_max_turns"] == 30 and worker["config"]["edit_timeout"] == 1200


def _derived_ahe_config():
    from tests.unit_tests.run.experiment_configurations import configuration

    config = configuration(
        benchmark="searchqa",
        method="ahe",
        harness="jiuwenswarm",
        overrides={
            "orchestrator": {"operators": {"rollout": {"use": "full_or_random_sampler"}}},
            "evaluation": {"benchmark": {"config": {"counts": {"train": 2, "val": 1, "test": 1}}}},
        },
    )
    config["orchestrator"]["operators"].pop("gate", None)
    config["name"] = "derived-ahe"
    return config


def test_jiuwen_ahe_compatibility_keeps_custom_operator_bindings_visible(tmp_path, monkeypatch):
    _native(tmp_path, monkeypatch)
    config = _derived_ahe_config()
    operators = config["orchestrator"]["operators"]
    path = tmp_path / "derived-ahe.yaml"
    plan = plan_experiment(
        path, tmp_path / "prepared", frozen=load_experiment(path, content=yaml.safe_dump(config).encode())
    )
    flow = plan["recipe"]["orchestrator"]
    assert flow["operators"]["rollout"] == {"use": "full_or_random_sampler"}
    assert "gate" not in flow["operators"]
    resolved_recipe = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"], components=False)
    bindings = resolved_recipe.config["orchestrator"]["operators"]
    assert bindings["gate"]["name"] == "AHEAttributionGate"
    operators["rollout"]["config"] = {"batch_size": 2, "num_epochs": 1, "seed": 42}
    resolved = load_experiment(path, content=yaml.safe_dump(config).encode())
    assert resolved["config"]["orchestrator"]["operators"]["rollout"] == operators["rollout"]


@pytest.mark.parametrize("gate", ["ahe_attribution_gate", "simple_hillclimb_gate"])
def test_jiuwen_ahe_compatibility_rejects_fixed_gate_override(tmp_path, monkeypatch, gate):
    _native(tmp_path, monkeypatch)
    config = _derived_ahe_config()
    config["orchestrator"]["operators"]["gate"] = {"use": gate}
    path = tmp_path / "derived-ahe.yaml"
    with pytest.raises(ValueError, match=r"orchestrator\.operators\.gate: .*fixed"):
        load_experiment(path, content=yaml.safe_dump(config).encode())
