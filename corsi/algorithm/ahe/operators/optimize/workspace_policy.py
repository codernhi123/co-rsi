# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Model-facing AHE workspace delivery limits."""

import json

from corsi.substrate.configuration import ConfigurationError, fields, integer
from corsi.substrate.yaml_config import load_builtin_defaults

_DEFAULTS = load_builtin_defaults("ahe_workspace")
DEFAULT_DIAGNOSIS_CHARS = _DEFAULTS["diagnosis_chars"]
DEFAULT_READ_LINES = _DEFAULTS["workspace_limits"]["read_default_lines"]
WORKSPACE_RECEIPT_LIMIT_ERROR = "Workspace receipt exceeds result_chars"
_MIN_RECEIPT_CHARS = len(json.dumps(dict(error=WORKSPACE_RECEIPT_LIMIT_ERROR)))


def workspace_limits(value=None):
    limits = fields({} if value is None else value, _DEFAULTS["workspace_limits"])
    for key, limit in limits.items():
        minimum = _MIN_RECEIPT_CHARS if key == "result_chars" else 1
        integer(limit, "workspace_limits." + key, minimum)
    if limits["read_default_lines"] > limits["read_max_lines"]:
        raise ConfigurationError("workspace_limits.read_default_lines", "Must fit within read_max_lines")
    return limits
