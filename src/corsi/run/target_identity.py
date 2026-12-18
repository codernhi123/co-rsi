# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare persisted Target bindings without loading their implementations."""

from corsi.kernel.component_identity import recipe_implementations

LOCAL_TARGET = ("corsi.adapters.targets.local", "LocalTarget")


def target_reference(reference):
    pair = reference["module"], reference["name"]
    if pair in {
        ("corsi.adapters.targets.harness.legacy", "SnapshotHarness"),
        ("corsi.adapters.targets.harness.agent", "AgentTarget"),
    }:
        return LOCAL_TARGET
    return pair


def frozen_target_binding(identity):
    """Identify the implementation and execution settings of a committed Target."""
    target = identity["config"].get("target", {})
    adapter = target.get("adapter") if isinstance(target, dict) else None
    if not isinstance(adapter, dict) or not {"module", "name"} <= adapter.keys():
        raise ValueError("Missing frozen Target adapter")
    module, name = target_reference(adapter)
    config = dict(adapter.get("config", {}))
    build = config.get("source_build_identity")
    if (module, name) == LOCAL_TARGET and isinstance(build, dict) and build:
        # The build identity binds the prepared source and its runtime. The
        # environment directory only locates those same inputs on this host.
        config.pop("source_environment", None)
    implementation = recipe_implementations(identity["implementations"]).get("target.adapter")
    return dict(adapter, module=module, name=name, config=config, implementation=implementation)
