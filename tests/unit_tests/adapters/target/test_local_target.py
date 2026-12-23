# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native LocalTarget owns the previous AgentTarget flow and bindings."""

import pytest

from corsi.adapters.target.base import Target
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.target.local import LocalTarget
from corsi.application.broker_environment import NATIVE_TYPES
from corsi.application.harness import bind_target_scoped_filter
from corsi.application.target_identity import target_reference
from corsi.harness.registry import harness, resolve


def test_native_default_and_compatibility_share_one_implementation():
    assert issubclass(LocalTarget, Target)
    assert AgentTarget is LocalTarget
    assert resolve(harness("liteagent").target) is LocalTarget
    assert ("corsi.adapters.target.local", "LocalTarget") in NATIVE_TYPES
    assert LocalTarget.metering == "external"
    assert LocalTarget.requires_usage


@pytest.mark.parametrize("module,name", [
    ("corsi.adapters.target.local", "LocalTarget"),
    ("corsi.adapters.target.harness.agent", "AgentTarget"),
])
def test_native_and_old_bindings_keep_backend_filter_and_transfer(module, name):
    binding = dict(module=module, name=name, config={"backend": "jiuwenswarm"})
    operators = {"filter": {"use": "resource_guard"}}
    bind_target_scoped_filter({"adapter": binding}, operators)
    assert operators["filter"]["config"]["backend"] == "jiuwenswarm"
    assert target_reference(binding) == ("corsi.adapters.target.local", "LocalTarget")
