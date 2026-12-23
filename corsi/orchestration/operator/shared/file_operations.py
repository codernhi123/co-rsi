# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict, ordered UTF-8 edits used by method and single-call patch policies."""

import json

from corsi.contracts.models import validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput


class FileOperationError(RuntimeError):
    """A valid batch could not be applied; its partial workspace cannot be committed."""


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidOperatorOutput(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def parse_operations(response):
    try:
        value = json.loads(response, object_pairs_hook=unique_fields)
    except (ValueError, TypeError) as exc:
        raise InvalidOperatorOutput(f"Invalid operations JSON: {exc}") from exc
    if not isinstance(value, dict) or set(value) != {"operations"} or not isinstance(value["operations"], list):
        raise InvalidOperatorOutput("Expected a JSON object containing only an operations list")
    fields = {
        "replace": {"op", "path", "old_text", "new_text"},
        "write": {"op", "path", "content"},
        "delete": {"op", "path"},
    }
    for operation in value["operations"]:
        if not isinstance(operation, dict) or not isinstance(operation.get("op"), str):
            raise InvalidOperatorOutput("Invalid file operation")
        if (
            operation["op"] not in fields
            or set(operation) != fields[operation["op"]]
            or not all(isinstance(v, str) for v in operation.values())
        ):
            raise InvalidOperatorOutput("Invalid operation fields")
        try:
            validate_relative_path(operation["path"])
        except ValueError as exc:
            raise InvalidOperatorOutput(str(exc)) from exc
        if operation["op"] == "replace" and not operation["old_text"]:
            raise InvalidOperatorOutput("replace.old_text must not be empty")
    return value["operations"]


def apply_operations(candidate, operations):
    for operation in operations:
        op, path = operation["op"], operation["path"]
        try:
            if op == "delete":
                candidate.read_bytes(path).decode("utf-8")
                candidate.delete(path)
                continue
            if op == "write":
                # Existing binary files cannot be rewritten through the text protocol.
                if path in candidate.list_paths():
                    candidate.read_bytes(path).decode("utf-8")
                text = operation["content"]
            else:
                text = candidate.read_bytes(path).decode("utf-8")
                old = operation["old_text"]
                first = text.find(old)
                if first < 0 or text.find(old, first + 1) >= 0:
                    raise FileOperationError(f"{path}: old_text must match exactly once")
                text = text.replace(old, operation["new_text"], 1)
            candidate.write_bytes(path, text.encode("utf-8"))
        except (OSError, UnicodeError) as exc:
            raise FileOperationError(f"{op} {path}: {exc}") from exc
