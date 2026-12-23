# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source environment fixture shared by Codex source build tests."""

import json
import subprocess

import pytest

from corsi.harness.codex import release_identity
from corsi.harness.codex.source import CORE_FILE, build
from tests.support.paths import git_executable


@pytest.fixture
def source_environment(tmp_path, monkeypatch):
    root = tmp_path / "environment"
    source = root / "upstream" / CORE_FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"base")
    subprocess.run([git_executable(), "init", "-q", root / "upstream"], check=True)
    subprocess.run([git_executable(), "-C", root / "upstream", "add", "."], check=True)
    baseline = root / "base-target" / build.PROFILE / "codex"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"baseline binary fixture")
    (root / "cargo").mkdir()
    (root / "artifacts").mkdir()
    identity = dict(
        release=release_identity(),
        toolchain=build.TOOLCHAIN,
        platform="linux/arm64",
        builder_image="fixture",
        profile=build.PROFILE,
        baseline_binary_sha256=build.binary_sha256(baseline),
    )
    (root / "environment.json").write_text(json.dumps(identity))
    monkeypatch.setattr(build, "_verify_source", lambda *args: None)
    return root, identity, source
