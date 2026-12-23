# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load trusted recipe functions and their optional parameter normalizer."""

import importlib
import inspect

_MOVED_TASK_MODULES = {
    "examples.paper_refinement.task": "examples.paper_refinement.src.task",
    "examples.paper_refinement.checks": "examples.paper_refinement.src.checks",
    "examples.paper_refinement.gate": "examples.paper_refinement.src.gate",
    "examples.cannbench_operator.checks": "examples.cannbench.src.checks",
    "examples.cannbench_operator.gate": "examples.cannbench.src.gate",
}


def _member(module, name):
    value = module
    for part in name.split("."):
        value = getattr(value, part)
    if not callable(value):
        raise ValueError(f"Task function must be callable: {module.__name__}.{name}")
    return value


def load_task_function(reference):
    if not isinstance(reference, dict):
        raise ValueError("Task function requires module and name")
    if (
        reference.keys() - {"module", "name", "normalize_parameters"}
        or not {"module", "name"} <= reference.keys()
        or any(not isinstance(value, str) or not value for value in reference.values())
    ):
        raise ValueError("Task function requires module and name")
    path = reference["module"]
    module = importlib.import_module(_MOVED_TASK_MODULES.get(path, path))
    normalize = reference.get("normalize_parameters")
    return _member(module, reference["name"]), _member(module, normalize) if normalize else None


def bind_task_function(reference, parameters, /, *args, **kwargs):
    function, _ = load_task_function(reference)
    if not isinstance(parameters, dict):
        raise ValueError("Task function parameters must be a mapping")
    # Separate expansion also rejects attempts to override managed keyword arguments.
    inspect.signature(function).bind(*args, **kwargs, **parameters)
    return function


def normalize_task_parameters(config, base_dir):
    if config.get("function") is not None:
        _, normalize = load_task_function(config["function"])
        if normalize is not None:
            config["parameters"] = normalize(config["parameters"], base_dir=base_dir)


def task_function_dependencies(config):
    if config.get("function") is None:
        return ()
    function, normalize = load_task_function(config["function"])
    return (function, normalize) if normalize else (function,)
