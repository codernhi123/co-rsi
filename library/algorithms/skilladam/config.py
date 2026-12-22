# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration for the bounded SearchQA integration."""

from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text


def normalize_config(config):
    result = fields(config, dict(
        batch_size=15, max_iterations=60, min_iterations=40, max_failures=10, base=4, minimum=1,
        beta=0.9, v_max=0.05, patch_attempts=3, variance_metric="correct",
        gate={"correct": {"min_gain": 0.04, "max_drop": 0.04}, "f1": {"min_gain": 0.025, "max_drop": 0.05}},
    ))
    for key in ("batch_size", "max_iterations", "min_iterations", "max_failures", "base", "minimum", "patch_attempts"):
        integer(result.get(key), key, 1)
    number(result.get("beta"), "beta", inclusive=True)
    number(result.get("v_max"), "v_max")
    if result.get("beta") >= 1 or result.get("minimum") > result.get("base"):
        raise ConfigurationError("orchestrator.config", "Invalid EMA or edit budget range")
    if result.get("min_iterations") > result.get("max_iterations"):
        raise ConfigurationError("min_iterations", "Must not exceed max_iterations")
    text(result["variance_metric"], "variance_metric")
    gate = result["gate"]
    if not isinstance(gate, dict) or not gate:
        raise ConfigurationError("gate", "Expected at least one metric rule")
    for metric, rule in gate.items():
        text(metric, "gate.metric")
        rule = fields(rule, {}, ("min_gain", "max_drop"))
        number(rule["min_gain"], f"gate.{metric}.min_gain", inclusive=True)
        number(rule["max_drop"], f"gate.{metric}.max_drop")
    return result


def validate_scope(config, scope):
    if not scope.get("editable") or any(not path.startswith("skills/") for path in scope.get("editable")):
        raise ConfigurationError("scope", "SkillAdam requires only skills/ paths to be editable")


def prepare(config, *, tasks, evaluation_options, operators, **requirements):
    options = normalize_config(config)
    expected = {
        "diagnose": ("library.algorithms.skilladam.operators.diagnose.memory", "IssueTracker"),
        "optimize": ("library.algorithms.skilladam.operators.optimize.proposal", "SkillProposal"),
    }
    for stage, identity in expected.items():
        binding = operators[stage]
        if (binding.get("module"), binding.get("name")) != identity:
            raise ConfigurationError(f"orchestrator.operators.{stage}", f"SkillAdam requires {identity[1]}")
    if sum(task.split == "train" for task in tasks) < options["batch_size"]:
        raise ConfigurationError("batch_size", "SkillAdam requires at least one full Train batch")
    if not any(task.split == "val" for task in tasks):
        raise ConfigurationError("evaluation", "SkillAdam requires a held-out baseline Validation split")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "SkillAdam requires one evaluation per task")
    return options, {}, False
