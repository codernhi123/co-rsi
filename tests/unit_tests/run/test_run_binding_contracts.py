# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated run binding, dataset inheritance, completion policy, and profile contracts."""

import os
from dataclasses import replace

import pytest
import yaml

from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.application.experiment import load_experiment
from corsi.application.native_methods import audit_eligible, completed, skips_initial_test_audit
from tests.unit_tests.run.experiment_configurations import entry, write_single_config
from tests.unit_tests.run.experiment_profiles import write_experiment_profile


@pytest.mark.parametrize("counts", [dict(train=12, val=4, test=16)])
def test_custom_size_is_inherited_by_baseline(tmp_path, counts):
    for mode in ("baseline", "evolution"):
        value = entry("searchqa", mode=mode, dataset="sampled")
        value["overrides"] = dict(
            evaluation=dict(benchmark=dict(config=dict(counts=counts))),
            orchestrator=dict(operators=dict(rollout=dict(use="epoch_batch_sampler", config=dict(batch_size=8)))),
        )
        path = tmp_path / (mode + ".yaml")
        write_single_config(path, value)
        config = load_experiment(path)["config"]
        assert config["evaluation"]["benchmark"]["config"]["counts"] == counts
        assert config["loop"]["max_attempts"] == (0 if mode == "baseline" else (counts["train"] + 7) // 8)


@pytest.mark.parametrize(
    "method,reason",
    [
        ("gepa", "epoch_limit"),
        ("opro", "attempt_limit"),
    ],
)
def test_method_completion_requires_matching_method_and_valid_terminal(method, reason):
    report = dict(reason=reason, selected_version="selected", complete_read=True)
    assert completed(report, dict(method=method))
    assert not completed(dict(report, reason="budget_exhausted"), dict(method=method))
    assert not completed(dict(report, complete_read=False), dict(method=method))
    if reason != "attempt_limit":
        assert not completed(report, dict(method="component_rca"))


def test_deadline_allows_only_auditable_selected_result_and_legacy_ace_can_finish():
    deadline = dict(reason="deadline", selected_version="selected", complete_read=True)
    assert audit_eligible(deadline)
    assert not completed(deadline)
    assert not audit_eligible(dict(deadline, selected_version=None))
    assert not audit_eligible(dict(deadline, complete_read=False))
    assert not audit_eligible(dict(deadline, reason="budget_exhausted"))
    assert completed(
        dict(deadline, reason="stream_finished"),
        dict(method="ace"),
    )


@pytest.mark.parametrize("reason", ["max_steps", "deadline"])
def test_automatic_initial_audit_policy_requires_a_valid_selection_and_explicit_opt_out(reason):
    config = dict(loop=dict(max_attempts=1), method="ahe", audit_initial_version=False)
    report = dict(reason=reason, root_id="initial", selected_version="initial", complete_read=True)
    assert skips_initial_test_audit(report, config)
    assert not skips_initial_test_audit(dict(report, selected_version="improved"), config)
    assert not skips_initial_test_audit(dict(report, complete_read=False), config)
    assert not skips_initial_test_audit(report, dict(config, loop=dict(max_attempts=0)))
    assert not skips_initial_test_audit(report, dict(config, audit_initial_version=True))
    assert not skips_initial_test_audit(report, dict(loop=dict(max_attempts=1), method="ahe"))


@pytest.mark.skipif(os.name != "posix", reason="Managed Kernel requires POSIX")
@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_recipe_experience_is_optional_and_checks_model_capability(recipe_config, tmp_path):
    from corsi.kernel.recipe import RecipeError
    from tests.support.recipe import resolve

    plain = resolve(recipe_config, tmp_path)
    assert "experience" not in plain.config
    recipe_config["experience"] = dict(operator=dict(use="model_summary"))
    with pytest.raises(RecipeError, match="capabilities"):
        resolve(recipe_config, tmp_path)
    recipe_config["experience"]["operator"] = dict(use="facts_only")
    configured = resolve(recipe_config, tmp_path)
    assert configured.config["experience"]["timeout"] == 60


def test_incompatible_task_kind_is_rejected_before_preparation(tmp_path, monkeypatch):
    monkeypatch.setitem(BENCHMARKS, "workspace_fixture", replace(BENCHMARKS["aime"], task_kind="workspace"))
    path = write_experiment_profile(tmp_path / "experiment.yaml", "aime")
    config = yaml.safe_load(path.read_text())
    config["evaluation"]["benchmark"]["use"] = "workspace_fixture"
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError, match="task kind"):
        load_experiment(path)


@pytest.mark.parametrize("selected", ["qa_text_v1"])
def test_public_target_config_chain_selects_only_qa_empty_tool_policy(selected):
    from corsi.adapters.shared.backends import create_target
    from corsi.adapters.target.local import LocalTarget
    from corsi.harness.harness_options import native_options
    from corsi.harness.jiuwenswarm import execution_options

    options = dict(backend="jiuwenswarm", source_dir="/fixed/swarm", python_executable="/fixed/python")
    if selected is not None:
        options["prompt_profile"] = selected
    normalized = LocalTarget.normalize_config(options, base_dir=None)
    resolved = execution_options(normalized)
    assert resolved["prompt_profile"] == ("qa_text_v1" if selected == "qa_text_v1" else None)
    assert resolved["allowed_tools"] == (() if selected == "qa_text_v1" else ("read_file",))
    with pytest.raises(ValueError, match="unified ACPTransport"):
        create_target(
            dict(api_key="local", base_url="http://127.0.0.1:1/v1", model_name="neutral"),
            "jiuwenswarm",
            **native_options(normalized),
        )


def test_delivery_quota_is_normal_only_with_a_readable_selected_version():
    report = dict(reason="delivery_limit", selected_version="verified", complete_read=True)
    assert completed(report)
    assert audit_eligible(report)
    assert not completed(dict(report, selected_version=None))
    assert not completed(dict(report, complete_read=False))
