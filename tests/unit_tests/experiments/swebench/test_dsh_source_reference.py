import gzip
import json
import shutil
import subprocess
from hashlib import sha256

import pytest

from corsi.harness.dsh import reference_source as reference
from corsi.substrate.storage._archive_storage import encode_json


def git(directory, *args):
    executable = shutil.which("git")
    if executable is None:
        pytest.skip("Git is required for the source checkout fixture")
    return subprocess.check_output([executable, "-C", str(directory), *args], text=True).strip()


@pytest.fixture
def source_checkout(tmp_path, monkeypatch):
    source = tmp_path / "upstream"
    source.mkdir()
    git(source, "init", "--quiet")
    code = "packages/core/agent/src/dispatch.ts"
    files = {
        "LICENSE": "MIT\n",
        "packages/core/agent/LICENSE": "Additional notice\n",
        code: "export const dispatch = 'pinned';\n",
    }
    for path, content in {
        **files,
        "packages/core/agent/tests/fixture.ts": "test fixture\n",
        "packages/client/unused.ts": "client code\n",
    }.items():
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (source / "packages/core/agent/src/link.ts").symlink_to(tmp_path / "private.ts")
    git(source, "add", ".")
    git(
        source,
        "-c",
        "user.name=CO-RSI",
        "-c",
        "user.email=corsi@example.test",
        "commit",
        "--quiet",
        "-m",
        "reference",
    )
    commit = git(source, "rev-parse", "HEAD")
    tag = "dsh-test"
    git(source, "tag", tag)
    (source / code).write_text("uncommitted local edit\n", encoding="utf-8")
    (source / "packages/core/agent/src/untracked.ts").write_text("untracked\n", encoding="utf-8")
    release = dict(commit=commit, repository=source.as_uri(), tag=tag)
    monkeypatch.setattr(reference, "release_identity", lambda: release)
    monkeypatch.setattr(reference, "_PROJECTION_SHA256", {commit: sha256(encode_json(files)).hexdigest()})
    return source, {path: content.encode() for path, content in files.items()}


def test_archives_only_the_pinned_source_and_reopens_without_checkout(tmp_path, source_checkout, monkeypatch):
    source, files = source_checkout
    archive = tmp_path / "run" / "reference.json.gz"
    descriptor = reference.freeze_reference_source(archive, checkout=source, offline=True)
    assert reference.read_reference_source(descriptor) == files
    assert reference.freeze_reference_source(archive, offline=True) == descriptor

    other = tmp_path / "other" / archive.name
    second = reference.freeze_reference_source(other, checkout=source, offline=True)
    assert other.read_bytes() == archive.read_bytes()
    relative = dict(second, path=other.name)
    assert reference.normalize_reference_source(relative, base_dir=other.parent) == second
    monkeypatch.setattr(reference, "release_identity", lambda: {"commit": "1" * 40})
    assert reference.read_reference_source(descriptor) == files


def test_rejects_changed_archive_and_wrong_source_release(tmp_path, source_checkout):
    source, _ = source_checkout
    archive = tmp_path / "reference.json.gz"
    descriptor = reference.freeze_reference_source(archive, checkout=source, offline=True)
    with pytest.raises(ValueError, match="Unknown pinned DSH source projection commit"):
        reference.read_reference_source(dict(descriptor, commit="0" * 40))
    archive.write_bytes(archive.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="SHA-256 differs"):
        reference.read_reference_source(descriptor)

    archive.unlink()
    archive.symlink_to(source / "LICENSE")
    with pytest.raises(ValueError, match="Not a regular file"):
        reference.freeze_reference_source(archive, checkout=source, offline=True)


def test_reuses_valid_cache_offline_and_rejects_changed_inventory(tmp_path, source_checkout):
    _, files = source_checkout
    commit = reference.release_identity()["commit"]
    cache = tmp_path / "cache"
    cached = cache / f"dsh-source-{commit}.json.gz"
    original = reference.freeze_reference_source(tmp_path / "first.json.gz", source_cache=cache)
    assert reference.read_reference_source(original) == files
    assert cached.is_file()

    archive = tmp_path / "archived.json.gz"
    descriptor = reference.freeze_reference_source(archive, source_cache=cache, offline=True)
    assert reference.read_reference_source(descriptor) == files

    document = json.loads(gzip.decompress(cached.read_bytes()))
    document["files"]["LICENSE"] = "changed"
    cached.write_bytes(gzip.compress(encode_json(document)))
    with pytest.raises(ValueError, match="pinned release projection"):
        reference.freeze_reference_source(tmp_path / "invalid.json.gz", source_cache=cache, offline=True)
    with pytest.raises(ValueError, match="requires a pinned Git checkout or source cache"):
        reference.freeze_reference_source(tmp_path / "missing.json.gz", offline=True)
