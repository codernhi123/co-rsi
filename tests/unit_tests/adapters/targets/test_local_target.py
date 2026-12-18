# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native LocalTarget owns the previous AgentTarget flow and bindings."""

import pytest

from corsi.adapters.targets.base import Target
from corsi.adapters.targets.harness.agent import AgentTarget
from corsi.adapters.targets.local import LocalTarget
from corsi.agents.registry import harness, resolve
from corsi.run.broker_environment import NATIVE_TYPES
from corsi.run.harness import bind_target_scoped_filter
from corsi.run.target_identity import target_reference


def test_native_default_and_compatibility_share_one_implementation():
    assert issubclass(LocalTarget, Target)
    assert AgentTarget is LocalTarget
    assert resolve(harness("liteagent").target) is LocalTarget
    assert ("corsi.adapters.targets.local", "LocalTarget") in NATIVE_TYPES
    assert LocalTarget.metering == "external"
    assert LocalTarget.requires_usage


@pytest.mark.parametrize("module,name", [
    ("corsi.adapters.targets.local", "LocalTarget"),
    ("corsi.adapters.targets.harness.agent", "AgentTarget"),
])
def test_native_and_old_bindings_keep_backend_filter_and_transfer(module, name):
    binding = dict(module=module, name=name, config={"backend": "jiuwenswarm"})
    operators = {"filter": {"use": "resource_guard"}}
    bind_target_scoped_filter({"adapter": binding}, operators)
    assert operators["filter"]["config"]["backend"] == "jiuwenswarm"
    assert target_reference(binding) == ("corsi.adapters.targets.local", "LocalTarget")
