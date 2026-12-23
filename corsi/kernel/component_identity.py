# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read persisted binding identities independently of implementation source."""

from copy import deepcopy


def runtime_identity(value):
    """Interpret old digest fields on runtime identity records in memory."""
    value = deepcopy(value)
    config = value["config"]
    config.pop("orchestrator_implementation", None)
    bindings = [
        config.get("target"),
        config.get("benchmark"),
        *config.get("operators", {}).values(),
    ]
    optional = (("model", "client"), ("experience", "operator"), ("pairwise", "evaluator"))
    for section, field in optional:
        owner = config.get(section)
        if isinstance(owner, dict):
            bindings.append(owner.get(field))
    for binding in bindings:
        discard_digest(binding)
    return value


def recipe_identity(value):
    """Return the binding identity used by the current Recipe contract."""
    value = deepcopy(value)
    value.pop("orchestrator_implementation", None)
    if "implementations" in value:
        value["implementations"] = recipe_implementations(value["implementations"])
    return value


def recipe_implementations(bindings):
    """Interpret the metadata of an already published Recipe identity."""
    return {
        path: {key: value for key, value in binding.items() if key != "source_sha256"}
        for path, binding in bindings.items()
    }


def discard_digest(binding):
    if isinstance(binding, dict) and "module" in binding:
        binding.pop("source_sha256", None)


def frozen_target_binding(identity):
    """Identify the implementation and execution settings of a committed Target."""
    from corsi.contracts.methods import target_reference

    target = identity["config"].get("target", {})
    adapter = target.get("adapter") if isinstance(target, dict) else None
    if not isinstance(adapter, dict) or not {"module", "name"} <= adapter.keys():
        raise ValueError("Missing frozen Target adapter")
    module, name = target_reference(adapter)
    config = dict(adapter.get("config", {}))
    build = config.get("source_build_identity")
    if (module, name) == ("corsi.adapters.target.local", "LocalTarget") and isinstance(build, dict) and build:
        # The build identity binds the prepared source and its runtime. The
        # environment directory only locates those same inputs on this host.
        config.pop("source_environment", None)
    implementation = recipe_implementations(identity["implementations"]).get("target.adapter")
    return dict(adapter, module=module, name=name, config=config, implementation=implementation)
