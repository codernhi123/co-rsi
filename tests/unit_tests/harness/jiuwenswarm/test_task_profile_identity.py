# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen C profile identity is enforced across public Target boundaries."""

import time

import pytest

from corsi.adapters.target.harness import jiuwenswarm as task_entry
from corsi.harness.jiuwenswarm import release_identity

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("identity", [None, {"profile": "qa_text_v1", "profile_version": "wrong"}])
def test_task_rejects_a_different_image_profile_before_environment_or_model(monkeypatch, identity):
    def unexpected(_):
        raise AssertionError("A mismatched profile must not begin backend setup")

    monkeypatch.setattr(task_entry, "checked_environment", unexpected)
    payload = dict(
        backend="jiuwenswarm",
        config={},
        max_turns=10,
        max_calls=11,
        deadline=time.time() + 300,
        timeout=300,
        enable_file_tools=False,
        upstream_stream=True,
        prompt_profile="qa_text_v1",
        runtime_identity=release_identity(),
    )
    if identity is not None:
        payload["prompt_profile_identity"] = identity
    with pytest.raises(ValueError, match="identity differs"):
        task_entry.preflight(payload)
