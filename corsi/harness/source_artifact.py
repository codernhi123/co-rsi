# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify and transport an artifact built from a pinned Node source snapshot."""

import json
from pathlib import Path

from corsi.substrate.sandbox.artifacts import (
    _artifact_key as _artifact_key,
)
from corsi.substrate.sandbox.artifacts import (
    artifact_mounts as artifact_mounts,
)
from corsi.substrate.sandbox.artifacts import (
    sha256_file as sha256_file,
)
from corsi.substrate.sandbox.artifacts import (
    unpack_artifact as unpack_artifact,
)
from corsi.substrate.sandbox.artifacts import (
    verified_artifact as verified_artifact,
)


def load_build_environment(directory, *, release, script, label):
    directory = Path(directory)
    receipt = directory / "environment.json"
    if receipt.is_symlink() or not receipt.is_file() or directory.stat().st_mode & 0o077:
        raise ValueError(f"{label} source requires a private environment prepared by corsi agent setup")
    value = json.loads(receipt.read_bytes())
    required_dirs = ("upstream", "prepared", "store", "artifacts")
    if (
        value["release"] != release
        or value["build_script"] != sha256_file(script)
        or not all(path.is_dir() and not path.is_symlink() for path in map(directory.joinpath, required_dirs))
    ):
        raise ValueError(f"{label} source build environment changed")
    return value


def source_options(config, base_dir, *, backend, load_environment):
    directory = config.pop("source_environment", None)
    expected = config.pop("source_build_identity", None)
    if not isinstance(directory, str) or not directory:
        raise ValueError(f"{backend} requires an explicit source_environment")
    directory = (Path(base_dir or Path.cwd()) / directory).resolve()
    current = load_environment(directory)
    if expected is not None and expected != current:
        raise ValueError(f"Frozen {backend} build identity differs from prepared environment")
    return dict(source_environment=str(directory), source_build_identity=current)
