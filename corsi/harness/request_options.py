# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Allowed provider extensions; role-owned request fields cannot be overridden."""

import math
from collections.abc import Mapping

EXTRA_BODY_FIELDS = frozenset(
    {
        "chat_template_kwargs",
        "enable_thinking",
        "top_k",
        "min_p",
        "repetition_penalty",
        "length_penalty",
        "include_stop_str_in_output",
    }
)


def validate_extra_body(value):
    if not isinstance(value, Mapping) or any(not isinstance(key, str) or key not in EXTRA_BODY_FIELDS for key in value):
        # Do not echo keys or values: configuration may contain credentials.
        raise ValueError("llm.extra_body must contain only supported provider extension fields")


def validate_execution_options(llm_config, max_turns, timeout):
    """Reject invalid budgets before creating workspaces or starting a process."""
    if not isinstance(llm_config, Mapping):
        raise ValueError("llm configuration must be a mapping")
    validate_extra_body(llm_config.get("extra_body", {}))
    if type(max_turns) is not int or max_turns <= 0:
        raise ValueError("max_turns must be a positive integer")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    model_api = llm_config.get("model_api", "auto")
    if not isinstance(model_api, str) or model_api not in {"auto", "chat_completions", "responses"}:
        raise ValueError("llm.model_api must be auto, chat_completions or responses")
    for key in ("max_tokens", "llm_max_retries"):
        if key == "max_tokens" and llm_config.get(key, 1) is None:
            continue  # Explicit null delegates the output limit to the provider.
        if key in llm_config and (type(llm_config[key]) is not int or llm_config[key] <= 0):
            raise ValueError(f"llm.{key} must be a positive integer")
