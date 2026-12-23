# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DSH's native Messages, runtime identity and gateway requirements."""

import pytest

from corsi.harness.dsh import execution_options, normalize_options, release_identity


@pytest.fixture
def task_options():
    return dict(
        container_image="dsh:fixture",
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
        max_calls=2,
    )


@pytest.mark.parametrize("effort", ["high"])
def test_normalizes_native_options_and_preserves_frozen_identity(task_options, effort):
    if effort is not None:
        task_options["reasoning_effort"] = effort

    normalized = normalize_options(task_options)

    assert normalized["model_api"] == "messages"
    assert normalized["provider"] == "deepseek-messages"
    assert normalized.get("reasoning_effort") == effort
    assert "max_turns" not in normalized
    assert normalize_options(normalized) == normalized
    assert execution_options(normalized) == dict(
        timeout=120,
        container_image="dsh:fixture",
        upstream_stream=True,
        max_calls=2,
        runtime_identity=release_identity(),
    )


@pytest.mark.parametrize(
    "key,value,error",
    [
        ("model_api", "chat_completions", "requires the Messages API"),
        ("runtime_identity", {"version": "other-release"}, "differs from this CO-RSI release"),
        ("trusted_model_gateway", False, "requires the trusted streaming Messages gateway"),
    ],
)
def test_rejects_options_outside_native_contract(task_options, key, value, error):
    if value is None:
        del task_options[key]
    else:
        task_options[key] = value
    if key in {"container_image", "model_only_network"}:
        # Other shared gateway guards would reject first while trusted egress is enabled.
        task_options["trusted_model_gateway"] = False
        if key == "container_image":
            task_options["model_only_network"] = False

    with pytest.raises(ValueError, match=error):
        normalize_options(task_options)
