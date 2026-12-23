# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pack, verify, unpack, and mount trusted source and candidate Worker artifacts."""

import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from pathlib import Path

from corsi.contracts.models import validate_relative_path
from corsi.substrate.json_io import load_json_strict, write_json_atomic
from corsi.substrate.process.environment import environment_value


def sha256_file(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Source artifact is missing")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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


def pack_candidate_files(files: dict[str, bytes], artifact_dir: str | Path) -> dict:
    """Validate relative paths, pack a deterministic tar.gz, and write its receipt."""
    if not isinstance(files, dict) or not files:
        raise ValueError("Candidate worker files must be a non-empty mapping")
    ordered = sorted(files.items())
    for name, content in ordered:
        validate_relative_path(name)
        if not isinstance(content, bytes):
            raise ValueError(f"Candidate worker file content must be bytes: {name}")

    manifest = {name: hashlib.sha256(content).hexdigest() for name, content in ordered}
    key = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()

    tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode="w") as archive:
        for name, content in ordered:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            archive.addfile(info, io.BytesIO(content))
    archive_bytes = gzip.compress(tar_buffer.getvalue(), mtime=0)
    sha256 = hashlib.sha256(archive_bytes).hexdigest()
    descriptor = {"key": key, "sha256": sha256}

    root = Path(artifact_dir)
    if root.is_symlink():
        raise ValueError("Candidate worker artifact directory cannot be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    artifact_path = root / f"{key}.tar.gz"
    receipt_path = root / f"{key}.json"

    if artifact_path.exists() and receipt_path.exists():
        if artifact_path.is_symlink() or receipt_path.is_symlink():
            raise ValueError("Candidate worker artifact or receipt cannot be a symlink")
        if sha256_file(artifact_path) == sha256 and load_json_strict(receipt_path.read_bytes()) == descriptor:
            return descriptor

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{key}.",
            suffix=".tar.gz.tmp",
            dir=root,
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(archive_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.chmod(0o444)
        os.replace(temp_path, artifact_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    write_json_atomic(receipt_path, descriptor)
    return descriptor


def candidate_worker_mounts(
    descriptor: dict,
    *,
    environment: str = "CORSI_CANDIDATE_WORKER_ARTIFACTS",
    target: str = "/opt/candidate-worker.tar.gz",
) -> list[dict]:
    """Return a read-only bind mount for a verified candidate Worker artifact."""
    return artifact_mounts(
        descriptor,
        environment=environment,
        target=target,
        label="Candidate Worker",
    )
