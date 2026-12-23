# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evo-Harness configuration validation, scope guards, and split checks."""

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

PLAN = "corsi.evo_harness.v1"


def normalize_config(config):
    result = fields(
        config,
        dict(
            mode="offline",
            num_epochs=1,
            batch_size=16,
            eval_steps=1,
            shuffle=True,
            seed=None,
            success_threshold=0.0,
            max_skills_per_topic=5,
            max_general_skills=5,
            min_general_failures=2,
            feedback_level="standard",
            do_propose=True,
            evolve_all=False,
            enable_topic_skills=True,
            enable_general_skills=True,
            skill_layout="flat",
            write_skill_tree=False,
            max_failed_summaries=30,
            max_evidence_chars=None,
        ),
    )
    if result["mode"] not in ("online", "offline"):
        raise ConfigurationError("mode", "Expected online or offline")
    for key in (
        "num_epochs",
        "batch_size",
        "eval_steps",
        "max_skills_per_topic",
        "max_general_skills",
        "min_general_failures",
        "max_failed_summaries",
    ):
        integer(result[key], key, 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    if result["max_evidence_chars"] is not None:
        integer(result["max_evidence_chars"], "max_evidence_chars", 1)
    number(result["success_threshold"], "success_threshold", inclusive=True)
    if result["feedback_level"] not in ("minimal", "standard", "full"):
        raise ConfigurationError("feedback_level", "Expected minimal, standard, or full")
    if result["skill_layout"] not in ("flat", "nested"):
        raise ConfigurationError("skill_layout", "Expected flat or nested")
    for key in (
        "shuffle",
        "do_propose",
        "evolve_all",
        "enable_topic_skills",
        "enable_general_skills",
        "write_skill_tree",
    ):
        if not isinstance(result[key], bool):
            raise ConfigurationError(key, "Expected a boolean")
    if not result["enable_topic_skills"] and not result["enable_general_skills"]:
        raise ConfigurationError(
            "enable_topic_skills",
            "At least one of enable_topic_skills or enable_general_skills must be true",
        )
    return result


def validate_scope(config, scope):
    if (
        scope.get("readonly")
        or not scope.get("editable")
        or any(not isinstance(path, str) or not path.startswith("skills/") for path in scope["editable"])
    ):
        raise ConfigurationError("scope", "Evo-Harness observes and edits only skills/ resources")


def prepare(config, *, tasks, **requirements):
    normalized = normalize_config(config)
    if not any(task.split == "train" for task in tasks):
        raise ValueError("Evo-Harness requires nonempty Train tasks")
    if normalized["mode"] == "offline" and not any(task.split == "val" for task in tasks):
        raise ValueError("Offline Evo-Harness requires nonempty Validation tasks")
    return normalized, {}, False
