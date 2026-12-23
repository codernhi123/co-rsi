# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read and write a container session's broker-checkpoints directory."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.worker.continuous_session.manager import read_json, write_json

DIRECTORY_NAME = "broker-checkpoints"


def root(session_directory) -> Path:
    return Path(session_directory) / DIRECTORY_NAME


def ensure_root(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Session checkpoints cannot use a symlink")
    return path


def pending_path(path: Path) -> Path:
    return path / "pending.json"


def read_pending(path: Path) -> dict:
    return read_json(pending_path(path))


def write_pending(path: Path, claim: dict) -> None:
    write_json(pending_path(path), claim)


def clear_pending(path: Path) -> None:
    pending_path(path).unlink(missing_ok=True)


def materialize_conversation(path: Path, turn: dict, destination: Path) -> None:
    if turn["previous_session_id"] is not None:
        shutil.copytree(path / str(turn["sequence"] - 1), destination / "conversation", symlinks=True)
        return
    (destination / "conversation").mkdir()
    (destination / "conversation/.initial").touch()


def discard_sequence(path: Path, sequence: int) -> None:
    orphan = path / str(sequence)
    if orphan.exists():
        shutil.rmtree(orphan)


def publish_conversation(path: Path, sequence: int, source: Path) -> None:
    with TemporaryDirectory(dir=path, prefix=".staging-") as staging:
        checkpoint = Path(staging) / "checkpoint"
        shutil.copytree(source, checkpoint)
        checkpoint.rename(path / str(sequence))
