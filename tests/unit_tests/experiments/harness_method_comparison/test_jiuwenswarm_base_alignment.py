# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Both Harnesses share measured budgets without sharing their native abilities."""

import pytest

from corsi.application.recipe.loader import infer_strategy, run_mode
from tests.unit_tests.run.experiment_configurations import configuration

pytestmark = pytest.mark.unit


def selected(experiments, backend, benchmark, *, method="component", mode="baseline", source="sampled"):
    del experiments
    if benchmark not in ("aime", "searchqa"):
        source = "local"
    return configuration(benchmark=benchmark, method=method, mode=mode, harness=backend, dataset=source)


def common_budgets(config):
    target = config["target"]["runtime"]
    fields = (
        "max_tokens",
        "max_retry_tokens",
        "max_turns",
        "max_calls",
        "timeout",
        "failure_policy",
        "reasoning_effort",
        "model_env",
        "api_key_env",
        "base_url_env",
        "model_only_network",
        "trusted_model_gateway",
        "upstream_stream",
    )
    return {key: target[key] for key in fields}


@pytest.mark.parametrize("benchmark", ["aime", "hotpotqa"])
def test_same_sampled_baseline_has_equal_budgets_and_original_dataset(tmp_path, benchmark):
    mini, jiuwen = [selected(tmp_path, backend, benchmark) for backend in ("liteagent", "jiuwenswarm")]
    assert common_budgets(mini) == common_budgets(jiuwen)
    target = jiuwen["target"]["runtime"]
    high_budget = benchmark in ("hotpotqa", "musique")
    assert (target["max_tokens"], target["timeout"], jiuwen["evaluation"]["execution_timeout"]) == (
        (32768, 600, 720) if high_budget else (16384, 300, 420)
    )
    assert target["max_turns"] == 10 and target["max_calls"] == 11
    assert mini["evaluation"] == jiuwen["evaluation"]
    assert mini["loop"] == jiuwen["loop"]
    assert mini["target"]["system_prompt"] == jiuwen["target"]["system_prompt"]
    assert mini["loop"]["max_attempts"] == jiuwen["loop"]["max_attempts"] == 0
    assert run_mode(mini) == run_mode(jiuwen) == "baseline"
    assert jiuwen["evaluation"]["benchmark"]["config"]["counts"]["test"] == {"aime": 20, "searchqa": 32}.get(
        benchmark, 2
    )


def test_evolution_worker_public_budget_matches_without_replacing_native_client(tmp_path):
    method, benchmark = "component", "hotpotqa"
    mini, jiuwen = [
        selected(tmp_path, backend, benchmark, method=method, mode="evolution")
        for backend in ("liteagent", "jiuwenswarm")
    ]
    workers = [config["worker"] for config in (mini, jiuwen)]
    assert [(worker["max_tokens"], worker["timeout"], worker["reasoning_effort"]) for worker in workers] == [
        (65536, 900, "high"),
        (65536, 900, "high"),
    ]
    assert workers[1]["max_turns"] == 1 and workers[1]["max_calls"] == 4
    assert workers[1]["model_api"] == "auto"
    assert not set(workers[1]) & {"type", "name", "resources", "container_image", "llm_max_retries"}
    assert infer_strategy(jiuwen["orchestrator"]) == "component_rca"
    assert jiuwen["scope"]["editable"] == ["prompt", "skill", "config"]
    assert jiuwen["scope"]["readonly"] == []


def test_aligned_task_limits_keep_harness_specific_permissions_and_api(tmp_path):
    mini, jiuwen = [selected(tmp_path, backend, "searchqa") for backend in ("liteagent", "jiuwenswarm")]
    left, right = mini["target"], jiuwen["target"]
    assert left["resources"] == "benchmark-evolution" and right["resources"] == "resources"
    assert left["runtime"]["enable_file_tools"] is True
    assert "enable_file_tools" not in right["runtime"] and "llm_max_retries" not in right["runtime"]
    assert left["runtime"]["model_api"] == "chat_completions" and right["runtime"]["model_api"] == "auto"
    assert right["runtime"]["prompt_profile"] == "qa_skill_v1"
    evolved = selected(tmp_path, "jiuwenswarm", "searchqa", mode="evolution")
    assert evolved["worker"]["reasoning_effort"] == "high" and evolved["worker"]["max_calls"] == 4
    assert evolved["scope"]["editable"] == ["prompt", "skill", "config"]


def test_search_hard_protocol_is_shared_only_for_sampled_skillopt_source(tmp_path):
    for backend in ("liteagent", "jiuwenswarm"):
        sampled = selected(tmp_path, backend, "searchqa")
        fixed = selected(tmp_path, backend, "searchqa", source="local")
        sampled_bench = sampled["evaluation"]["benchmark"]
        fixed_bench = fixed["evaluation"]["benchmark"]
        assert sampled_bench["config"]["source"] == "skillopt2000"
        assert sampled_bench["variant"] == "skillopt-hard-f1"
        assert fixed_bench["config"]["source"] == "local"
        assert fixed_bench["variant"] == "text-em-f1"
