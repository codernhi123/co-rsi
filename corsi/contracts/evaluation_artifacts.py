# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content-addressed evaluation artifact manifest data contracts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class ArtifactEntry:
    """Content-addressed metadata for a single collected Stage A artifact."""

    path: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> ArtifactEntry:
        return cls(
            path=str(raw["path"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class ArtifactManifest:
    """Immutable manifest recording Stage A outputs handed off to Stage B or regrade."""

    schema_version: str = "1.0"
    run_id: str = ""
    execution_id: str = ""
    snapshot_id: str = ""
    collected: tuple[ArtifactEntry, ...] = ()
    missing_optional: tuple[str, ...] = ()
    rejected_unsafe: tuple[dict[str, object], ...] = ()
    task_id: str = ""
    handoff_mode: Literal["bundle", "snapshot"] = "bundle"
    snapshot_ref: str | None = None
    working_dir: str = "/workspace"

    def __post_init__(self) -> None:
        object.__setattr__(self, "collected", tuple(self.collected))
        object.__setattr__(self, "missing_optional", tuple(self.missing_optional))
        object.__setattr__(self, "rejected_unsafe", tuple(dict(item) for item in self.rejected_unsafe))
        if self.handoff_mode not in ("bundle", "snapshot"):
            raise ValueError(f"Unsupported ArtifactManifest handoff_mode: {self.handoff_mode!r}")

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "snapshot_id": self.snapshot_id,
            "task_id": self.task_id,
            "handoff_mode": self.handoff_mode,
            "working_dir": self.working_dir,
            "collected": [entry.to_dict() for entry in self.collected],
            "missing_optional": list(self.missing_optional),
            "rejected_unsafe": [dict(item) for item in self.rejected_unsafe],
        }
        if self.snapshot_ref is not None:
            payload["snapshot_ref"] = self.snapshot_ref
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> ArtifactManifest:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("ArtifactManifest JSON must be an object")
        raw_collected = data.get("collected", ())
        entries = tuple(ArtifactEntry.from_dict(item) for item in raw_collected)
        raw_mode = data.get("handoff_mode", "bundle")
        handoff_mode: Literal["bundle", "snapshot"] = "snapshot" if raw_mode == "snapshot" else "bundle"
        if raw_mode not in ("bundle", "snapshot"):
            raise ValueError(f"Unsupported ArtifactManifest handoff_mode: {raw_mode!r}")
        raw_snap = data.get("snapshot_ref")
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            run_id=str(data.get("run_id", "")),
            execution_id=str(data.get("execution_id", "")),
            snapshot_id=str(data.get("snapshot_id", "")),
            collected=entries,
            missing_optional=tuple(str(p) for p in data.get("missing_optional", ())),
            rejected_unsafe=tuple(dict(item) for item in data.get("rejected_unsafe", ())),
            task_id=str(data.get("task_id", "")),
            handoff_mode=handoff_mode,
            snapshot_ref=str(raw_snap) if isinstance(raw_snap, str) and raw_snap else None,
            working_dir=str(data.get("working_dir", "/workspace")),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> ArtifactManifest:
        return cls.from_json(path.read_text(encoding="utf-8"))
