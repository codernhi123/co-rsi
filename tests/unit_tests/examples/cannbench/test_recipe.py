# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example Recipe configuration and component bindings."""

import os

import pytest

from examples.cannbench.optimize_operator import build_recipe, prepare_seed
from tests.support.cannforge import write_fake_cannforge
from tests.support.paths import PROJECT
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs, make_dataset
from tests.unit_tests.examples.cannbench.knowledge_files import resources

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="Component validation requires POSIX"),
    pytest.mark.usefixtures("local_component_checks"),
]


@pytest.mark.skipif(os.name != "posix", reason="Component validation requires POSIX")
def test_formal_task_uses_only_generic_operators(tmp_path):
    dataset, source, _ = inputs(tmp_path)
    bundle = resources(tmp_path / "bundle")
    seed = prepare_seed(source, tmp_path / "seed", dataset_root=dataset, operator="level1/exp", knowledge_dir=bundle)
    config = build_recipe(
        dataset, seed, operator="level1/exp", agent_uid=10001, evaluation=dict(command="unused", timeout=10)
    ).config
    stages = config["orchestrator"]["operators"]
    assert stages["diagnose"]["name"] == "ArtifactAgentDiagnoser"
    assert stages["optimize"]["name"] == "ArtifactAgent"
    assert stages["filter"]["name"] == "TaskFunctionFilter"
    assert stages["gate"]["name"] == "TaskFunctionGate"
    assert stages["gate"]["config"]["function"] == {
        "module": "examples.cannbench.src.gate", "name": "admit",
    }
    assert stages["filter"]["config"]["function"] == {
        "module": "examples.cannbench.src.checks", "name": "check_artifact",
    }
    assert stages["gate"]["config"]["parameters"] == {"min_relative_gain": 0.015}
    assert config["evaluation"]["benchmark"]["config"]["profiling"]["enabled"] is True
    assert stages["filter"]["config"]["parameters"] == {}
    for stage in ("diagnose", "optimize"):
        assert stages[stage]["config"]["benchmark_tools"] == []
        assert stages[stage]["config"]["delivery_policy"] == "platform"
        assert stages[stage]["config"]["session_service"]["config"]["require_delivery_validation"] is False
    assert stages["optimize"]["config"]["session_service"]["name"] == "CANNPublicValidationSession"
    assert all(".cannbench" not in ref["module"] for ref in stages.values())


def test_official_mode_requires_an_evaluation_command(tmp_path):
    from examples.cannbench.optimize_brief import build_recipe

    dataset = make_dataset(tmp_path / "data")
    rsi_root = tmp_path / "rsi"
    write_fake_cannforge(rsi_root)
    with pytest.raises(ValueError, match="official grading requires --eval-command"):
        build_recipe(dataset, PROJECT / "examples/cannbench/seed", rsi_root=rsi_root)


def test_brief_recipe_passes_official_verifier_configuration(tmp_path):
    from examples.cannbench.optimize_brief import build_recipe

    dataset = make_dataset(tmp_path / "data")
    rsi_root = tmp_path / "rsi"
    write_fake_cannforge(rsi_root)
    recipe = build_recipe(
        dataset,
        PROJECT / "examples/cannbench/seed",
        rsi_root=rsi_root,
        mode="agent",
        grading_mode="official",
        levels=[1],
        train=0,
        val=1,
        eval_command="bash scripts/run_evaluation.sh --source-dir {project} "
        "--task-dir {task_dir} --operator {operator} --device-id {device} "
        "--reports-dir {reports}",
        eval_cwd="/opt/cann-bench",
        eval_device="0",
        eval_kind="ssh",
        eval_host="verifier.example.invalid",
        eval_user="verifier",
        eval_remote_workdir="/test/work/{run_id}/{nonce}",
        eval_password_env="CORSI_TEST_VERIFIER_PASSWORD",
    )
    config = recipe.config
    assert config["evaluation"]["benchmark"]["config"]["mode"] == "official"
    grading = config["evaluation"]["benchmark"]["config"]["eval"]
    assert grading["device"] == "0" and grading["cwd"] == "/opt/cann-bench"
    assert grading["kind"] == "ssh" and grading["ssh_host"] == "verifier.example.invalid"
    assert grading["remote_workdir"] == "/test/work/{run_id}/{nonce}"
    assert grading["password_env"] == "CORSI_TEST_VERIFIER_PASSWORD"
    assert config["scope"]["editable"] == ["brief.md"]
    assert config["target"]["include"] == ["brief.md"]


def test_agent_mode_requires_the_outer_script_checkout(tmp_path):
    from examples.cannbench.optimize_brief import build_recipe

    dataset = make_dataset(tmp_path / "data")
    with pytest.raises(ValueError, match="rsi_root"):
        build_recipe(
            dataset, PROJECT / "examples/cannbench/seed", eval_command="evaluate",
        )


def test_brief_cli_accepts_official_modes_and_rejects_retired_stub(tmp_path):
    flag = "--mode"
    from examples.cannbench.optimize_brief import _parser

    common = ["init", "--run-dir", str(tmp_path / "run"), "--dataset-root", str(tmp_path)]
    parser = _parser()
    assert parser.parse_args(common).mode == "agent"
    explicit = parser.parse_args([*common, "--mode", "agent", "--grading-mode", "official"])
    assert (explicit.mode, explicit.grading_mode) == ("agent", "official")
    with pytest.raises(SystemExit) as error:
        parser.parse_args([*common, flag, "stub"])
    assert error.value.code == 2
