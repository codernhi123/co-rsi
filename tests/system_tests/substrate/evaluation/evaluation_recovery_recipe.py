# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for evaluation recovery fixtures."""

import json

import yaml

from tests.unit_tests.harness.smoke_recipe import prepare


def recipe(tmp_path, *, failure_policy="score", retries=2, count=3):
    path = prepare(tmp_path / "input")
    config = yaml.safe_load(path.read_text())
    config["loop"].update(max_attempts=0, total_timeout=300)
    config["target"]["adapter"]["config"].update(
        max_tokens=16, max_retry_tokens=64, failure_policy=failure_policy, max_turns=1, timeout=30
    )
    config["evaluation"].update(execution_timeout=35, recovery=dict(max_retries=retries, initial_delay=0, max_delay=0))
    test = path.parent / "tasks/test.jsonl"
    test.write_text(
        "".join(
            json.dumps(
                dict(
                    task_id=f"test-{i}",
                    group=f"family-{i}",
                    prompt=f"Return 42 for item {i}.",
                    expected="42",
                    grading="exact",
                )
            )
            + "\n"
            for i in range(count)
        )
    )
    config["evaluation"]["benchmark"]["config"]["test"] = "tasks/test.jsonl"
    path.write_text(yaml.safe_dump(config))
    return path


def environment(monkeypatch, llm):
    for key, value in (
        ("OPENAI_API_KEY", llm["api_key"]),
        ("OPENAI_BASE_URL", llm["base_url"]),
        ("MODEL_NAME", llm["model_name"]),
    ):
        monkeypatch.setenv(key, value)
