# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment recipe loading, composition, scope resolution, and policy helpers."""

_EXPORTS = {
    "ConfigKind": ("loader", "ConfigKind"),
    "ConfigLoadError": ("loader", "ConfigLoadError"),
    "LoadedConfig": ("loader", "LoadedConfig"),
    "RunMode": ("loader", "RunMode"),
    "detect_config_kind": ("loader", "detect_config_kind"),
    "detect_config_kind_from_path": ("loader", "detect_config_kind_from_path"),
    "frozen_evaluation_reason": ("scope", "frozen_evaluation_reason"),
    "infer_strategy": ("loader", "infer_strategy"),
    "load_config": ("loader", "load_config"),
    "normalize_scope": ("policy", "normalize_scope"),
    "query_experiment_scope": ("scope", "query_experiment_scope"),
    "read_document": ("composition", "read_document"),
    "run_mode": ("loader", "run_mode"),
    "validate_action": ("composition", "validate_action"),
    "verify_frozen": ("composition", "verify_frozen"),
}


def __getattr__(name: str):
    if name in _EXPORTS:
        from importlib import import_module

        submod, attr = _EXPORTS[name]
        value = getattr(import_module(f"corsi.application.recipe.{submod}"), attr)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = list(_EXPORTS)
