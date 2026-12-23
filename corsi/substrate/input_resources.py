# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate component-owned declarations without accessing their resources."""

from pathlib import Path

from .configuration import ConfigurationError, fields, json_copy, text


def declarations(component, config):
    if not hasattr(component, "input_resources"):
        return None
    hook = component.input_resources
    if not callable(hook):
        raise ConfigurationError("input_resources", "Expected a callable resource declaration")
    value = json_copy(hook(json_copy(config)))
    if not isinstance(value, list):
        raise ConfigurationError("input_resources", "Expected a list of input resources")
    result = []
    for index, item in enumerate(value):
        prefix = f"input_resources.{index}"
        try:
            resource = fields(item, {}, ("field", "path", "kind"))
            text(resource["field"], "field")
            text(resource["path"], "path")
            if not Path(resource["path"]).is_absolute() or "\0" in resource["path"]:
                raise ConfigurationError("path", "Expected an absolute local path")
            if resource["kind"] not in ("file", "directory"):
                raise ConfigurationError("kind", "Expected file or directory")
        except ConfigurationError as exc:
            raise ConfigurationError(f"{prefix}.{exc.path}".rstrip("."), exc.reason) from None
        result.append(resource)
    return result
