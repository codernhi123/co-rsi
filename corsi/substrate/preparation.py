# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run preparation resources and adapter handoff, independent of scheduling."""

import hashlib
import os
import re
import time
from pathlib import Path
from typing import TypedDict

from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

from .configuration import json_copy


class TargetRuntime(TypedDict):
    directory: str
    run_id: str
    root_id: str
    public_artifacts: list
    conditions: dict


def execution_artifact_references(result):
    """Validate named Target outputs against the execution's published artifacts."""
    references = result.get("result_artifacts", {})
    if not isinstance(references, dict):
        raise ValueError("Named execution artifacts require a mapping")
    published = result.get("artifacts", [])
    if not isinstance(published, list):
        raise ValueError("Execution artifacts require a list")
    for name, reference in references.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(reference, dict):
            raise ValueError("Invalid named execution artifact")
        if reference.keys() != {"path", "sha256"} or reference not in published:
            raise ValueError("Invalid named execution artifact")
        path, digest = reference["path"], reference["sha256"]
        valid_path = isinstance(path, str) and path.startswith(("agent-outputs/", "target-outputs/"))
        valid_digest = isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
        if not valid_path or not valid_digest:
            raise ValueError("Invalid named execution artifact")
    return references


class ScoringContext:
    def __init__(self, prepared, config, *, directory, run_id, root_id, evaluation_dispatch=None):
        self.directory, self.run_id, self.root_id = Path(directory), run_id, root_id
        self.config, self.dispatch = json_copy(config), json_copy(evaluation_dispatch)
        self._references = {
            ref["path"]: ref["sha256"] for ref in prepared["public_artifacts"] + prepared["private_artifacts"]
        }

    def read_artifact(self, reference):
        path, digest = reference["path"], reference["sha256"]
        if self._references.get(path) != digest:
            raise ValueError("Undeclared Benchmark artifact")
        data = read_regular(self.directory, path)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Benchmark artifact digest changed")
        return data

    def read_execution_artifact(self, result, name):
        reference = execution_artifact_references(result).get(name)
        if reference is None:
            raise ValueError(f"Missing named execution artifact: {name}")
        data = read_regular(self.directory, reference["path"])
        if hashlib.sha256(data).hexdigest() != reference["sha256"]:
            raise ValueError("Execution artifact digest changed")
        return data

    def write_artifact(self, path, value):
        execution = os.environ.get("CORSI_EXECUTION_ID")
        if not execution:
            raise ValueError("Benchmark evidence requires an active managed call")
        scope = hashlib.sha256(execution.encode()).hexdigest()
        prefix = f"grading-evidence/{scope}"
        archive = Archive(self.directory / prefix, self.run_id)
        ref = archive.write_artifact(path, value)
        return dict(ref, path=f"{prefix}/{ref['path']}")


class PreparationContext:
    def __init__(self, directory, run_id, execution_id, deadline):
        self.run_id, self.execution_id, self.deadline = run_id, execution_id, deadline
        store = SnapshotStore(directory, FileRules(lambda _: True, "preparation"))
        self._archive = Archive(directory, run_id, snapshots={run_id: store})

    def _path(self, path):
        if self.deadline is not None and time.time() >= self.deadline:
            raise TimeoutError("Preparation deadline reached")
        if not isinstance(path, str) or not path.startswith(("public/", "private/")):
            raise ValueError("Preparation artifacts require public/ or private/ namespace")
        return f"preparation/{path}"

    def write_bytes(self, path, value):
        return self._archive.write_artifact(self._path(path), value)

    def write_json(self, path, value):
        return self._archive.write_json_artifact(self._path(path), json_copy(value))

    def write_artifact(self, path, value):
        """Public array writer compatibility for the existing numerical data generator."""
        return self.write_bytes(f"public/{path}", value)
