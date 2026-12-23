# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate immutable source artifacts before exposing one binary to a Task."""

import json
import re
from pathlib import Path

from corsi.harness.codex.source.build import ARTIFACT_PATH, binary_sha256
from corsi.substrate.process.environment import environment_value


def task_mounts(descriptor):
    if (
        not isinstance(descriptor, dict)
        or set(descriptor) != {"key", "sha256"}
        or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in descriptor.values())
    ):
        raise ValueError("Invalid Codex source artifact identity")
    required_root = environment_value("CORSI_CODEX_SOURCE_ARTIFACTS")
    if not required_root:
        raise ValueError("Broker has no trusted Codex source artifact directory")
    root = Path(required_root).resolve(strict=True)
    key = descriptor["key"]
    manifest = root / (key + ".json")
    binary = root / (key + ".codex")
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("Codex source artifact receipt is missing")
    if json.loads(manifest.read_bytes()) != descriptor or binary_sha256(binary) != descriptor["sha256"]:
        raise ValueError("Codex source artifact identity differs from Broker receipt")
    return [dict(Type="bind", Source=str(binary), Target=ARTIFACT_PATH, ReadOnly=True)]
