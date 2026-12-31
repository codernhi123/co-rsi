# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compile the published Office examples using only the synthetic Office archive."""

from collections import Counter
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.binding import resolve_reference
from corsi.adapters.benchmark.workbuddy_office.dataset import verified_tasks
from corsi.application.experiment import ExperimentError, load_experiment, plan_experiment, prepare_validated_experiment
from corsi.application.harness import experiment_harness
from corsi.harness.registry import HARNESSES
from corsi.kernel.recipe import normalize_recipe

pytest_plugins = ["tests.unit_tests.adapters.benchmark.workbuddy_office.test_data"]

EXAMPLES = Path(__file__).resolve().parents[3] / "examples/workbuddy_office"


def test_office_sandbox_selection_uses_registered_capability(monkeypatch):
    backend = HARNESSES["jiuwenswarm"]
    monkeypatch.setitem(HARNESSES, "custom_office", backend)

    selected = experiment_harness("custom_office", {"use": "workbuddy_office", "variant": "rule"})

    assert selected.target == HARNESSES["sandbox_agent"].target
    assert selected.target_options == backend.sandbox_options_factory


@pytest.mark.usefixtures("configuration_checks")
@pytest.mark.parametrize("mode", ["eval50", "evolution"])
def test_workbuddy_office_recipe(office, mode):
    config = yaml.safe_load((EXAMPLES / f"{mode}.yaml").read_bytes())
    config["evaluation"]["benchmark"]["config"]["archive"] = "local.tar.gz"
    path = office["root"] / "experiment.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    root = office["root"] / "input"
    operation = "evaluate" if mode == "eval50" else "run"
    plan = plan_experiment(path, root, operation=operation)
    plan["checked_recipe"] = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"])
    prepare_validated_experiment(plan, root, dataset_cache=office["cache"], offline=True)
    recipe = yaml.safe_load((root / "recipe.yaml").read_bytes())
    assert recipe == plan["recipe"]
    normalized = plan["checked_recipe"].config["evaluation"]["benchmark"]
    assert normalized["config"]["manifest"] == str(root / "dataset/manifest.json")
    target = recipe["target"]["adapter"]
    assert target["name"] == "SandboxAgentTarget"
    assert target["config"]["agent_argv"] == ["/opt/agent/run"]
    assert target["config"]["handoff_mode"] == "snapshot"
    assert (root / "source/prompts/system.md").read_bytes().strip()
    benchmark = recipe["evaluation"]["benchmark"]
    assert benchmark["use"] == "workbuddy_office"
    assert benchmark["variant"] == "rule"
    assert resolve_reference(benchmark)["name"] == "RuleOffice"
    assert benchmark["config"] == {
        "manifest": "dataset/manifest.json",
        "image": "workbuddy-office-agent:local",
    }
    rows = list(verified_tasks(root / benchmark["config"]["manifest"]))
    assert len({key for _, key, _ in rows}) == 50
    splits = Counter(split for split, _, _ in rows)
    if mode == "eval50":
        assert splits == {"test": 50}
        assert recipe["evaluation"]["repetitions"] == 1
        assert recipe["orchestrator"]["use"] == "evaluation"
        assert recipe["loop"]["max_attempts"] == 0
        assert recipe["worker"] is None
    else:
        assert splits == {"train": 30, "val": 10, "test": 10}
        assert recipe["loop"]["max_attempts"] == 1
        assert recipe["worker"]["client"]["config"]["backend"] == "liteagent"
        assert recipe["scope"]["editable"] == ["prompts/system.md"]


def _office_tasks(office, mode):
    from corsi.harness.jiuwenswarm import SEED

    config = yaml.safe_load((EXAMPLES / f"jiuwenswarm/{mode}.yaml").read_bytes())
    config["evaluation"]["benchmark"]["config"]["archive"] = "local.tar.gz"
    path = office["root"] / f"{mode}.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    root = office["root"] / mode
    plan = plan_experiment(path, root, operation="evaluate" if mode == "baseline" else "run")
    plan["checked_recipe"] = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"])
    prepare_validated_experiment(plan, root, dataset_cache=office["cache"], offline=True)
    recipe = yaml.safe_load((root / "recipe.yaml").read_bytes())
    assert recipe == plan["recipe"]
    target = recipe["target"]["adapter"]
    assert target["name"] == "SandboxAgentTarget"
    assert target["config"] == dict(
        config["target"]["runtime"],
        transport="command",
        agent_argv=["/opt/jiuwenswarm/run-sandbox"],
        timeout=600,
        allowed_domains=[],
        required_files_only=True,
        required_files=["prompts/system.md"],
        handoff_mode="snapshot",
        candidate_network_mode="egress-gateway",
        base_url_env="OPENAI_BASE_URL",
        api_key_env="OPENAI_API_KEY",
        model_env="MODEL_NAME",
    )
    assert (root / "source/prompts/system.md").read_bytes() == (SEED / "prompts/system.md").read_bytes()
    benchmark = recipe["evaluation"]["benchmark"]["config"]
    assert benchmark["image"] == "corsi-jiuwenswarm-office:local"
    assert recipe["evaluation"]["benchmark"]["variant"] == "rule"
    assert "scoring" not in benchmark
    tasks = [(split, key) for split, key, _ in verified_tasks(root / benchmark["manifest"])]
    assert Counter(split for split, _ in tasks) == {"train": 30, "val": 10, "test": 10}
    if mode == "baseline":
        assert recipe["worker"] is None
        assert recipe["loop"]["max_attempts"] == 0
    else:
        assert recipe["worker"]["client"]["config"]["backend"] == "liteagent"
        assert recipe["scope"]["editable"] == ["prompts/system.md"]
        assert recipe["loop"]["max_attempts"] == 1
    return tasks


@pytest.mark.usefixtures("configuration_checks")
def test_jiuwenswarm_office_same_tasks_and_native_prompt(office, monkeypatch):
    # Office runs in its task image even if the local JiuwenSwarm installation is unavailable.
    monkeypatch.setenv("CORSI_JIUWENSWARM_BIN_DIR", str(office["root"] / "missing" / "bin"))
    assert _office_tasks(office, "baseline") == _office_tasks(office, "gepa")


@pytest.mark.parametrize("key", ["handoff_mode", "transport", "candidate_network_mode"])
def test_jiuwenswarm_rejects_office_runtime_override(tmp_path, key):
    doc = yaml.safe_load((EXAMPLES / "jiuwenswarm/gepa.yaml").read_bytes())
    doc["target"]["runtime"][key] = "override"
    with pytest.raises(ExperimentError, match=key):
        load_experiment(tmp_path / "experiment.yaml", content=yaml.safe_dump(doc).encode())


@pytest.mark.parametrize("changes", [{"timeout": -999}, {"judge_model": {}}, {"judge": {}}, {"scoring": "rules"}])
def test_office_rejects_invalid_rule_at_load(tmp_path, changes):
    doc = yaml.safe_load((EXAMPLES / "eval50.yaml").read_bytes())
    doc["evaluation"]["benchmark"]["config"].update(changes)
    with pytest.raises(ExperimentError, match=next(iter(changes))):
        load_experiment(tmp_path / "experiment.yaml", content=yaml.safe_dump(doc).encode())


@pytest.mark.usefixtures("configuration_checks")
def test_local_archive_offline_preflight(office):
    from corsi.application.doctor import environment_checks

    doc = yaml.safe_load((EXAMPLES / "eval50.yaml").read_bytes())
    doc["evaluation"]["benchmark"]["config"].update(archive="local.tar.gz", task_ids=["id-1"])
    path = office["root"] / "experiment.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    plan = plan_experiment(path, office["root"] / "input", operation="evaluate")
    resolved = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"])
    checks = environment_checks(
        resolved.config,
        planned=True,
        offline=True,
        dataset_cache=office["cache"],
        data_plan=plan["data_plan"],
        input_resources=resolved.input_resources,
        generated_resources=plan["generated_resources"],
        include_host=False,
    )
    assert next(item for item in checks if item["id"] == "data.cache")["status"] == "pass"
    assert not office["cache"].exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_load_office_composite(tmp_path, explicit):
    doc = yaml.safe_load((EXAMPLES / "eval50.yaml").read_bytes())
    benchmark = doc["evaluation"]["benchmark"]
    if explicit:
        benchmark["variant"] = "composite"
    else:
        benchmark.pop("variant")
    benchmark["config"]["judge_model"] = {"model": "example"}
    path = tmp_path / "experiment.yaml"
    loaded = load_experiment(path, content=yaml.safe_dump(doc).encode())
    assert loaded["config"]["evaluation"]["benchmark"]["variant"] == "composite"
    benchmark["config"]["judge_model"]["max_calls"] = -1
    with pytest.raises(ExperimentError, match="max_calls"):
        load_experiment(path, content=yaml.safe_dump(doc).encode())
