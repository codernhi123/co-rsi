# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict JSON loading and atomic publication."""

import json
import os
import tempfile
from pathlib import Path


def write_json_record(stream, value, **options):
    """Serialize before writing so a failed encoding cannot emit a partial record."""
    stream.write(json.dumps(value, **options) + "\n")


def load_json_strict(value):
    """Reject ambiguous or non-JSON protocol data before interpreting it."""

    def reject_constant(_):
        raise ValueError("Non-finite JSON value")

    def unique_object(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("Duplicate JSON object key")
            result[key] = item
        return result

    return json.loads(value, parse_constant=reject_constant, object_pairs_hook=unique_object)


def write_json_atomic(path, value):
    """Publish a complete JSON report, preserving the previous file on failure."""
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="." + path.name + ".",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
