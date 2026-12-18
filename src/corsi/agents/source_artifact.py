# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify and transport an artifact built from a pinned Node source snapshot."""

import hashlib
import json
import re
import tarfile
from pathlib import Path

from corsi.substrate.process.environment import environment_value


def sha256_file(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Source artifact is missing")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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


def _artifact_key(descriptor):
    if (
        not isinstance(descriptor, dict)
        or set(descriptor) != {"key", "sha256"}
        or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in descriptor.values())
    ):
        raise ValueError("Invalid source artifact identity")
    return descriptor["key"]


def verified_artifact(descriptor, directory, *, label):
    """Check a trusted store receipt and return the verified archive path."""
    key = _artifact_key(descriptor)
    root = Path(directory).resolve(strict=True)
    receipt, artifact = root / (key + ".json"), root / (key + ".tar.gz")
    if receipt.is_symlink() or not receipt.is_file() or json.loads(receipt.read_bytes()) != descriptor:
        raise ValueError(f"{label} source artifact receipt is missing or differs")
    if sha256_file(artifact) != descriptor["sha256"]:
        raise ValueError(f"{label} source artifact content differs from receipt")
    return artifact


def artifact_mounts(descriptor, *, environment, target, label):
    directory = environment_value(environment)
    if not directory:
        raise ValueError(f"Broker has no trusted {label} source artifact directory")
    artifact = verified_artifact(descriptor, directory, label=label)
    return [dict(Type="bind", Source=str(artifact), Target=str(target), ReadOnly=True)]


def unpack_artifact(descriptor, artifact, runtime):
    _artifact_key(descriptor)
    if sha256_file(artifact) != descriptor["sha256"]:
        raise ValueError("Mounted source artifact content differs from receipt")
    runtime.mkdir()
    with tarfile.open(artifact) as stream:
        stream.extractall(runtime, filter="data")
    return runtime
