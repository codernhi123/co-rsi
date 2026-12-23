# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Structured action primitives and schema validation for RSI operators."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum


class ActionPrimitive(StrEnum):
    """Structured action primitives permitted to RSI operators instead of raw shell execution."""

    READ_FILE = "read_file"
    PATCH_FILE = "patch_file"
    RUN_PUBLIC_TESTS = "run_public_tests"
    QUERY_HISTORY = "query_history"
    SUBMIT_CANDIDATE = "submit_candidate"


_ALLOWED_FIELDS_BY_ACTION: dict[ActionPrimitive, frozenset[str]] = {
    ActionPrimitive.READ_FILE: frozenset({"action", "path", "start_line", "end_line"}),
    ActionPrimitive.PATCH_FILE: frozenset({"action", "path", "diff", "content"}),
    ActionPrimitive.RUN_PUBLIC_TESTS: frozenset({"action", "test_paths", "timeout_sec"}),
    ActionPrimitive.QUERY_HISTORY: frozenset({"action", "query", "limit"}),
    ActionPrimitive.SUBMIT_CANDIDATE: frozenset({"action", "summary", "changed_files"}),
}

_REQUIRED_FIELDS_BY_ACTION: dict[ActionPrimitive, frozenset[str]] = {
    ActionPrimitive.READ_FILE: frozenset({"action", "path"}),
    ActionPrimitive.PATCH_FILE: frozenset({"action", "path"}),
    ActionPrimitive.RUN_PUBLIC_TESTS: frozenset({"action"}),
    ActionPrimitive.QUERY_HISTORY: frozenset({"action"}),
    ActionPrimitive.SUBMIT_CANDIDATE: frozenset({"action"}),
}


def validate_action_schema(action: Mapping[str, object]) -> None:
    """Validate that an operator action uses a known ActionPrimitive and allowed fields only."""
    if not isinstance(action, Mapping):
        raise ValueError("Action must be a mapping")
    raw_action = action.get("action")
    if not isinstance(raw_action, str):
        raise ValueError("Action missing string 'action' field")

    try:
        primitive = ActionPrimitive(raw_action)
    except ValueError as exc:
        raise ValueError(f"Forbidden or unknown action primitive: {raw_action!r}") from exc

    keys = set(action.keys())
    allowed = _ALLOWED_FIELDS_BY_ACTION[primitive]
    unknown = sorted(keys - allowed)
    if unknown:
        raise ValueError(f"Unknown fields for action {primitive.value!r}: {unknown}")

    required = _REQUIRED_FIELDS_BY_ACTION[primitive]
    missing = sorted(required - keys)
    if missing:
        raise ValueError(f"Missing required fields for action {primitive.value!r}: {missing}")

    if primitive in (ActionPrimitive.READ_FILE, ActionPrimitive.PATCH_FILE):
        path = action.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"Action {primitive.value!r} requires a non-empty string 'path'")

    if primitive == ActionPrimitive.PATCH_FILE:
        has_diff = isinstance(action.get("diff"), str)
        has_content = isinstance(action.get("content"), str)
        if not has_diff and not has_content:
            raise ValueError("Action 'patch_file' requires string 'diff' or 'content'")
