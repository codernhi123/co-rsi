# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify shared workspace projection with an actual isolated UID."""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.live_env


@pytest.mark.skipif(os.name != "posix" or os.getuid() != 0, reason="Root UID isolated Worker")
def test_agents_share_readonly_bytes_but_edit_separate_projects():
    from corsi.adapters.worker.agentic.workspace import _SHARED, scan, staging

    before = {"context/knowledge/doc": b"shared test knowledge", "project/build.sh": b"original"}
    with staging(before, 1000, shared_readonly={"context/knowledge/doc"}) as (_, a, _):
        with staging(before, 1000, shared_readonly={"context/knowledge/doc"}) as (_, b, _):
            assert (a / "context/knowledge/doc").resolve() == (b / "context/knowledge/doc").resolve()
            assert (a / "context/knowledge/doc").stat().st_uid == 0
            assert not (a / "context/knowledge/doc").stat().st_mode & 0o222
            import subprocess
            import sys

            denied = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import pathlib,sys;pathlib.Path(sys.argv[1]).write_text('bad')",
                    str((a / "context/knowledge/doc").resolve()),
                ],
                user=10001,
                group=10001,
                capture_output=True,
            )
            assert denied.returncode != 0
            assert (a / "context/knowledge/doc").read_bytes() == before["context/knowledge/doc"]
            (a / "project/build.sh").write_bytes(b"changed")
            assert (b / "project/build.sh").read_bytes() == b"original"
            assert scan(b, 1000, _SHARED[str(b)]) == before
            (b / "context/knowledge/doc").unlink()
            (b / "context/knowledge/doc").symlink_to("/etc/passwd")
            with pytest.raises(Exception, match="Shared readonly resource changed"):
                scan(b, 1000, _SHARED[str(b)])


@pytest.mark.skipif(os.name != "posix" or os.getuid() != 0, reason="Root UID isolated Worker")
def test_shared_context_is_readable_under_production_umask():
    import subprocess
    import sys

    from corsi.adapters.worker.agentic.workspace import scan, staging

    before = {"context/knowledge/doc": b"public frozen knowledge"}
    import tempfile

    cache = Path(tempfile.gettempdir()) / "corsi-root-readonly-v1"
    cache.mkdir(mode=0o700, exist_ok=True)
    cache.chmod(0o700)
    previous = os.umask(0o077)
    try:
        with staging(before, 1000, shared_readonly=set(before)) as (_, workspace, _):
            target = (workspace / "context/knowledge/doc").resolve()
            read = subprocess.run(
                [sys.executable, "-c", "import pathlib,sys;print(pathlib.Path(sys.argv[1]).read_text())", str(target)],
                user=10001,
                group=10001,
                capture_output=True,
                text=True,
            )
            assert read.returncode == 0, read.stderr
            assert read.stdout.strip() == "public frozen knowledge"
            assert scan(workspace, 1000) == before
    finally:
        os.umask(previous)
