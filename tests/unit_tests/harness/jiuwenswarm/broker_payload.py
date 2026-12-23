# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for jiuwenswarm broker fixtures."""

from corsi.harness.jiuwenswarm import release_identity


def llm():
    return dict(
        api_key="private-model-key",
        base_url="https://private-provider.invalid/v1",
        model_name="model",
        max_tokens=128,
    )


def task_payload():
    return dict(
        backend="jiuwenswarm",
        config=dict(llm(), reasoning_effort="high"),
        max_turns=1,
        max_calls=4,
        upstream_stream=True,
        runtime_identity=release_identity(),
    )
