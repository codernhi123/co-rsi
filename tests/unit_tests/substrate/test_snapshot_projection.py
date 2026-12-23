# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for V1 TreeManifest-based selective snapshot materialization."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from corsi.contracts.models import FileState
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotError, SnapshotStore, build_snapshot

pytestmark = pytest.mark.unit


def test_projection_checks_full_identity_without_reading_unselected_cas(tmp_path: Path, monkeypatch) -> None:
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    unselected_bytes = b"knowledge" * 100000
    root = store.save(
        build_snapshot(
            {
                "context/knowledge/doc": FileState(unselected_bytes, False),
                "project/build.sh": FileState(b"echo ok", True),
            }
        )
    )
    snapshot = store.save(build_snapshot(dict(root.files), parent=root))
    unselected_sha = hashlib.sha256(unselected_bytes).hexdigest()

    original_verify = store.cas.verify_object

    def forbid_unselected_verify(sha256: str, *, expected_size: int | None = None):
        assert sha256 != unselected_sha, "Unselected CAS object must not be verified or read"
        return original_verify(sha256, expected_size=expected_size)

    monkeypatch.setattr(store.cas, "verify_object", forbid_unselected_verify)
    monkeypatch.setattr(store.cas, "read_bytes", lambda *a, **kw: pytest.fail("Full CAS read should not happen"))

    with store.materialize_selected(snapshot.snapshot_id, lambda p: p.startswith("project/")) as workspace:
        assert not (workspace / "context").exists()
        assert (workspace / "project/build.sh").read_bytes() == b"echo ok"
        assert (workspace / "project/build.sh").stat().st_mode & 0o111

    # Tampering manifest metadata for unselected file invalidates snapshot_id and rejects projection.
    manifest_path = store.directory / f"{snapshot.snapshot_id}.json"
    manifest_path.write_text(manifest_path.read_text(encoding="utf-8").replace(unselected_sha, "f" * 64, 1))
    with pytest.raises(SnapshotError):
        with store.materialize_selected(snapshot.snapshot_id, lambda p: p.startswith("project/")):
            pytest.fail("corrupt manifest accepted")


def test_cann_target_uses_project_projection(tmp_path: Path, monkeypatch) -> None:
    import io
    import tarfile
    from types import SimpleNamespace

    from corsi.adapters.target.cannbench.product import CannBenchProduct

    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    snapshot = store.save(
        build_snapshot(
            {
                "context/knowledge/doc": FileState(b"private knowledge", False),
                "project/build.sh": FileState(b"echo ok", True),
            }
        )
    )
    monkeypatch.setattr(SnapshotStore, "load", lambda *a: pytest.fail("full snapshot loaded"))
    target = CannBenchProduct(tmp_path, "level1/exp")
    target.execution = SimpleNamespace(
        score_project=lambda snapshot, task, data, project, **kw: {"artifacts": [project]},
    )
    result = target.execute(
        snapshot.snapshot_id,
        SimpleNamespace(public_input={"spec_dir": "level1/exp"}, task_id="t", content_id="c", repetition=0),
        timeout=10,
    )
    data = (tmp_path / result["output"]["project"]["path"]).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        assert bundle.getnames() == ["build.sh"]


def test_large_snapshot_projects_and_reopens_with_original_identity(tmp_path: Path, monkeypatch) -> None:
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    large = b"\x01" * (16 * 1024 * 1024 + 1)
    root = store.save(build_snapshot({"context.bin": FileState(large, False)}))
    snapshot = store.save(
        build_snapshot(
            {
                **root.files,
                "project/data.bin": FileState(large, True),
            },
            parent=root,
        )
    )

    reopened = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"), create=False)
    manifest = reopened.load_manifest(snapshot.snapshot_id)
    assert manifest.files["context.bin"].size == len(large)

    with reopened.materialize_selected(snapshot.snapshot_id, lambda path: path.startswith("project/")) as workspace:
        assert not (workspace / "context.bin").exists()
        assert (workspace / "project/data.bin").read_bytes() == large
        assert (workspace / "project/data.bin").stat().st_mode & 0o111
    assert reopened.load(snapshot.snapshot_id) == snapshot
