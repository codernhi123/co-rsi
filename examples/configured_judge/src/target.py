"""Publish explicitly configured frozen snapshot files as named task artifacts."""

import hashlib
import time
import uuid
from pathlib import Path, PurePosixPath

from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class FrozenArtifactsTarget:
    no_model = True
    metering = "none"
    retry_safe = True
    execution_timeout = 30

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {}, required=("files",))
        if not isinstance(value["files"], dict) or not value["files"]:
            raise ValueError("Named files required")
        for name, path in value["files"].items():
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(path, str)
                or not path
                or PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts
                or "\\" in path
            ):
                raise ValueError("Invalid artifact path")
        return value

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"], config["files"])

    def __init__(self, directory, files):
        self.directory, self.files = Path(directory), files

    def execute(self, snapshot_id, task, *, timeout):
        started = time.monotonic()
        snapshot = SnapshotStore(self.directory, FileRules(lambda _: True, "frozen-artifacts"), create=False).load(
            snapshot_id
        )
        named = {}
        for name, path in self.files.items():
            data = snapshot.files[path].content
            relative = f"target-outputs/{uuid.uuid4().hex}"
            target = self.directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            named[name] = dict(path=relative, sha256=hashlib.sha256(data).hexdigest())
        return dict(
            status="completed",
            output=None,
            answer="See named artifacts.",
            result_artifacts=named,
            artifacts=list(named.values()),
            elapsed=time.monotonic() - started,
        )
