# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit method resources, checked before model calls and before file edits."""

import json
from collections.abc import Mapping

from corsi.contracts.models import validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.file_operations import apply_operations, unique_fields
from corsi.substrate.configuration import ConfigurationError, fields


def normalize_object(value, kind):
    result = fields(value, {"kind": kind}, ("paths",))
    if result["kind"] != kind:
        raise ConfigurationError("optimization_object.kind", f"Expected {kind}")
    paths = result["paths"]
    if not isinstance(paths, list) or not paths:
        raise ConfigurationError("optimization_object.paths", "Expected nonempty path list")
    for path in paths:
        try:
            validate_relative_path(path)
        except ValueError as exc:
            raise ConfigurationError("optimization_object.paths", str(exc)) from exc
    if len(paths) != len(set(paths)):
        raise ConfigurationError("optimization_object.paths", "Duplicate paths")
    return result


def read_object(files, obj):
    """Validate bytes, not extensions; return parsed playbooks for comparison."""
    result = {}
    for path in obj["paths"]:
        try:
            content = files[path].decode("utf-8")
            if not content.strip():
                raise ValueError("Expected nonempty UTF-8 content")
            if obj["kind"] == "instruction":
                result[path] = content
                continue
            value = json.loads(content, object_pairs_hook=unique_fields)
            if not isinstance(value, dict) or set(value) != {"entries"}:
                raise ValueError("Playbook must contain only entries")
            if not isinstance(value["entries"], list):
                raise ValueError("Playbook entries must be a list")
            ids = set()
            for entry in value["entries"]:
                if not isinstance(entry, dict) or set(entry) != {"id", "content"}:
                    raise ValueError("Each playbook entry needs exactly id and content")
                if any(not isinstance(entry[k], str) or not entry[k].strip() for k in ("id", "content")):
                    raise ValueError("Playbook id and content must be nonempty strings")
                if entry["id"] in ids:
                    raise ValueError("Duplicate playbook entry id")
                ids.add(entry["id"])
            result[path] = value
        except (KeyError, ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(f"Invalid optimization object {path}: {exc}") from exc
    return result


class _Preview:
    """In-memory batch simulation; never writes the actual candidate."""

    def __init__(self, files):
        self.files = dict(files)

    def list_paths(self):
        return tuple(self.files)

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, content):
        self.files[path] = content


def validate_patch(candidate, obj, operations):
    for operation in operations:
        if operation["path"] not in obj["paths"] or operation["op"] not in ("write", "replace"):
            raise InvalidOperatorOutput("Method may only write/replace declared optimization objects")
    files = {p: candidate.read_bytes(p) for p in obj["paths"]}
    before = read_object(files, obj)
    preview = _Preview(files)
    apply_operations(preview, operations)
    after = read_object(preview.files, obj)
    if obj["kind"] == "playbook":
        for path in obj["paths"]:
            previous = before[path]["entries"]
            current = after[path]["entries"]
            if current[: len(previous)] != previous:
                raise InvalidOperatorOutput("ACE must preserve existing entries and their order")


def derive_instruction_defaults(scope, operators, *, diagnose_names, optimize_names):
    """Fill instruction optimization_object and diagnose modules from scope.editable."""
    if not isinstance(scope, Mapping) or not isinstance(operators, dict):
        return
    editable = scope.get("editable")
    if not isinstance(editable, list):
        return
    paths = [p for p in editable if isinstance(p, str) and p.strip() and "*" not in p]
    if not paths:
        return
    targets = (("diagnose", *diagnose_names), ("optimize", *optimize_names))
    for stage, aliases, pairs in targets:
        binding = operators.get(stage)
        if not isinstance(binding, dict):
            continue
        if binding.get("use") not in aliases and (binding.get("module"), binding.get("name")) not in pairs:
            continue
        cfg = dict(binding.get("config") or {})
        changed = False
        if "optimization_object" not in cfg:
            cfg["optimization_object"] = {"kind": "instruction", "paths": list(paths)}
            changed = True
        if stage == "diagnose" and "components" not in cfg and "modules" not in cfg:
            cfg["modules"] = {"instruction": list(paths)}
            changed = True
        if changed:
            operators[stage] = dict(binding, config=cfg)
