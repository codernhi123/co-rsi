# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for SandboxBackend protocol, ExecutionRecord transitions, sanitizer, and backend resolver."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from corsi.substrate.sandbox import payload as sandbox_payload
from corsi.substrate.sandbox.backends import (
    ExecutionRecord,
    ExecutionState,
    SandboxUnavailableError,
    cpu_quota_env,
    resolve_backend,
    sanitize_copy_out_tar,
)
from corsi.substrate.sandbox.backends.bwrap_linux import BwrapLinuxBackend
from corsi.substrate.sandbox.backends.docker_backend import DockerSandboxBackend
from corsi.substrate.sandbox.backends.seatbelt_darwin import SeatbeltDarwinBackend


def _make_tar(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for info, data in entries:
            if data is None:
                archive.addfile(info)
            else:
                archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.unit
def test_execution_record_valid_and_invalid_transitions() -> None:
    record = ExecutionRecord(
        run_id="run-1",
        execution_id="exec-1",
        role="candidate",
        request_digest="abc",
        deadline_at=9999999999.0,
    )
    assert record.state == ExecutionState.PREFLIGHT_CHECKING
    record.transition_to(ExecutionState.PENDING_CREATE)
    record.transition_to(ExecutionState.RUNNING)
    record.transition_to(ExecutionState.COLLECTING_ARTIFACTS)
    record.transition_to(ExecutionState.DESTROYING)
    assert record.cleanup_confirmed is False
    record.transition_to(ExecutionState.CLEANUP_CONFIRMED)
    assert record.cleanup_confirmed is True

    with pytest.raises(ValueError, match="Illegal ExecutionState transition"):
        record.transition_to(ExecutionState.RUNNING)

    tombstoned = ExecutionRecord(
        run_id="run-2",
        execution_id="exec-2",
        role="verifier",
        request_digest="def",
        deadline_at=9999999999.0,
    )
    tombstoned.transition_to(ExecutionState.PENDING_CREATE)
    tombstoned.transition_to(ExecutionState.CANCELLED_TOMBSTONE)
    with pytest.raises(ValueError):
        tombstoned.transition_to(ExecutionState.RUNNING)


@pytest.mark.unit
@pytest.mark.parametrize("invalid", [0, -2, True, 1.5])
def test_cpu_quota_env_values_and_validation(invalid: object) -> None:
    env = cpu_quota_env(4)
    assert env["GOMAXPROCS"] == "4"
    assert env["MAKEFLAGS"] == "-j4"
    assert env["CMAKE_BUILD_PARALLEL_LEVEL"] == "4"
    assert env["RAYON_NUM_THREADS"] == "4"
    assert env["OMP_NUM_THREADS"] == "4"
    assert env["UV_CONCURRENCY"] == "4"
    assert env["OPENBLAS_NUM_THREADS"] == "4"
    assert env["MKL_NUM_THREADS"] == "4"

    with pytest.raises(ValueError):
        cpu_quota_env(invalid)  # type: ignore[arg-type]


def _unsafe_tar_entries() -> list[tuple[tarfile.TarInfo, bytes | None]]:
    sym = tarfile.TarInfo("link")
    sym.type = tarfile.SYMTYPE
    sym.linkname = "/etc/passwd"

    hard = tarfile.TarInfo("hard")
    hard.type = tarfile.LNKTYPE
    hard.linkname = "other"

    dev = tarfile.TarInfo("devnode")
    dev.type = tarfile.CHRTYPE

    traversal = tarfile.TarInfo("../escape.txt")
    traversal.size = 2

    nested_git = tarfile.TarInfo("sub/.git/config")
    nested_git.size = 2

    return [
        (sym, None),
        (hard, None),
        (dev, None),
        (traversal, b"hi"),
        (nested_git, b"hi"),
    ]


@pytest.mark.unit
def test_sanitize_copy_out_tar_strips_suid_and_rejects_unsafe_entries() -> None:
    suid_file = tarfile.TarInfo("bin/tool")
    payload = b"#!/bin/sh\necho ok\n"
    suid_file.size = len(payload)
    suid_file.mode = 0o4755  # SUID + 0755

    sgid_file = tarfile.TarInfo("bin/sgid_tool")
    sgid_file.size = len(payload)
    sgid_file.mode = 0o2750  # SGID + 0750

    raw = _make_tar([(suid_file, payload), (sgid_file, payload)])
    clean_bytes, meta = sanitize_copy_out_tar(raw)
    assert len(meta["files"]) == 2
    assert meta["rejected"] == []

    with tarfile.open(fileobj=io.BytesIO(clean_bytes), mode="r:*") as clean_tar:
        modes = {m.name: m.mode for m in clean_tar}
    assert modes["bin/tool"] == 0o755
    assert modes["bin/sgid_tool"] == 0o750

    # collect_rejected=True collects unsafe entries while keeping safe ones
    good = tarfile.TarInfo("ok.txt")
    good.size = 4
    good.mode = 0o644
    mixed_raw = _make_tar([*_unsafe_tar_entries(), (good, b"good")])
    filtered_bytes, filtered_meta = sanitize_copy_out_tar(mixed_raw, collect_rejected=True)
    assert [f["path"] for f in filtered_meta["files"]] == ["ok.txt"]
    reasons = {r["reason"] for r in filtered_meta["rejected"]}
    assert {"link_forbidden", "special_file_forbidden", "path_escape", "nested_git_forbidden"} <= reasons
    with tarfile.open(fileobj=io.BytesIO(filtered_bytes), mode="r:*") as ft:
        assert ft.getnames() == ["ok.txt"]


@pytest.mark.unit
@pytest.mark.parametrize("bad_index", [0, 1, 2, 3, 4])
def test_sanitize_copy_out_tar_rejects_unsafe_entry(bad_index: int) -> None:
    bad_info, bad_data = _unsafe_tar_entries()[bad_index]
    bad_raw = _make_tar([(bad_info, bad_data)])
    with pytest.raises(ValueError):
        sanitize_copy_out_tar(bad_raw)


@pytest.mark.unit
def test_resolve_backend_fail_closed() -> None:
    with pytest.raises(SandboxUnavailableError, match="Windows"):
        resolve_backend("os_light", platform="win32")

    with pytest.raises(SandboxUnavailableError, match="no implicit fallback"):
        resolve_backend("microvm", platform="linux")

    with pytest.raises(SandboxUnavailableError, match="no implicit fallback"):
        resolve_backend("unknown_level", platform="linux")  # type: ignore[arg-type]

    assert isinstance(resolve_backend("os_light", platform="linux"), BwrapLinuxBackend)
    assert isinstance(resolve_backend("os_light", platform="darwin"), SeatbeltDarwinBackend)
    assert isinstance(resolve_backend("runc", platform="linux", engine=object()), DockerSandboxBackend)
    assert isinstance(resolve_backend("runsc", platform="linux", engine=object()), DockerSandboxBackend)


@pytest.mark.unit
def test_payload_tar_primitives_round_trip(tmp_path: Path) -> None:
    raw = sandbox_payload.pack_relative_tar({"sub/a.txt": b"alpha", "b.txt": b"beta"})
    assert sandbox_payload.extract_tar_to_bytes_map(raw) == {"sub/a.txt": b"alpha", "b.txt": b"beta"}
    assert sandbox_payload.extract_tar_to_bytes_map(b"") == {}

    dest = tmp_path / "dest"
    dest.mkdir()
    sandbox_payload.safe_extract_tar(raw, dest)
    assert (dest / "sub" / "a.txt").read_bytes() == b"alpha"

    packed = sandbox_payload.pack_directory_paths(dest, ["sub", "b.txt"])
    assert sandbox_payload.extract_tar_to_bytes_map(packed) == {"sub/a.txt": b"alpha", "b.txt": b"beta"}
    assert sandbox_payload.extract_tar_to_bytes_map(sandbox_payload.pack_directory_paths(dest, [])) == {}
