# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Owned POSIX process ranges, native observation and durable closure evidence."""

import ctypes
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from corsi.substrate.process.supervision import ExecutionUncertain


class _BSDInfo(ctypes.Structure):
    # Darwin sys/proc_info.h: PROC_PIDTBSDINFO, including start-time identity.
    _uint32_fields = (
        "flags",
        "status",
        "xstatus",
        "pid",
        "ppid",
        "uid",
        "gid",
        "ruid",
        "rgid",
        "svuid",
        "svgid",
        "reserved",
    )
    _fields_ = [(name, ctypes.c_uint32) for name in _uint32_fields]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "jobc", "tdev", "tpgid")]
    _fields_ += [
        ("nice", ctypes.c_int32),
        ("start_sec", ctypes.c_uint64),
        ("start_usec", ctypes.c_uint64),
    ]


class ProcessProbe:
    def __init__(self):
        if sys.platform == "darwin":
            self.backend = "libproc"
            try:
                self.api = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            except OSError:
                if not shutil.which("ps", path=os.defpath):
                    raise ExecutionUncertain("Neither libproc nor ps is available") from None
                self.backend = "ps"
                return
            self.api.proc_listpids.argtypes = [
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            self.api.proc_listpids.restype = ctypes.c_int
            self.api.proc_pidinfo.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            self.api.proc_pidinfo.restype = ctypes.c_int
        elif sys.platform.startswith("linux") and Path("/proc").is_dir():
            self.backend = "procfs"
        elif os.name == "posix" and sys.platform.startswith("linux") and shutil.which("ps", path=os.defpath):
            self.backend = "ps"
        else:
            raise ExecutionUncertain("Process observation requires Linux /proc or macOS libproc")

    @staticmethod
    def _ps_rows():
        executable = shutil.which("ps", path=os.defpath)
        if executable is None:
            raise ExecutionUncertain("ps observation utility is unavailable")
        result = subprocess.run(
            [executable, "-axo", "pid=,pgid=,lstart=,stat="],
            capture_output=True,
            text=True,
            timeout=1,
            env=dict(os.environ, LC_ALL="C"),
        )
        if result.returncode or result.stderr.strip():
            raise ExecutionUncertain("ps observation failed")
        rows = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 8 or not fields[0].isdigit() or not fields[1].isdigit():
                raise ExecutionUncertain("Incomplete ps process row")
            rows.append(
                dict(
                    pid=int(fields[0]),
                    pgid=int(fields[1]),
                    start=" ".join(fields[2:7]),
                    zombie=fields[7].startswith("Z"),
                )
            )
        if not rows or not any(row["pid"] == os.getpid() for row in rows):
            raise ExecutionUncertain("ps enumeration did not cover the observer")
        return rows

    def identity(self, pid):
        if self.backend == "ps":
            return next((row for row in self._ps_rows() if row["pid"] == pid), None)
        if self.backend == "procfs":
            try:
                raw = Path(f"/proc/{pid}/stat").read_text()
            except (FileNotFoundError, ProcessLookupError):
                return None
            fields = raw.rsplit(") ", 1)[1].split()
            return dict(pid=pid, pgid=int(fields[2]), start=fields[19], zombie=fields[0] == "Z")
        row = _BSDInfo()
        ctypes.set_errno(0)
        size = self.api.proc_pidinfo(pid, 3, 0, ctypes.byref(row), ctypes.sizeof(row))
        if size != ctypes.sizeof(row):
            error = ctypes.get_errno()
            if size == 0 and error in (errno.ESRCH, errno.ENOENT):
                return None
            raise ExecutionUncertain(f"Incomplete libproc identity for pid {pid}: errno={error}")
        return dict(
            pid=pid,
            pgid=row.pgid,
            start=f"{row.start_sec}:{row.start_usec}",
            zombie=row.status == 5,
        )

    def observe(self, groups):
        groups = set(groups)
        rows = []
        if self.backend == "ps":
            return dict(
                backend="ps",
                complete=True,
                groups=sorted(groups),
                members=[row for row in self._ps_rows() if row["pgid"] in groups],
            )
        if self.backend == "procfs":
            pids = [int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()]
        else:
            pids = []
            for group in groups:
                ctypes.set_errno(0)
                count = self.api.proc_listpids(2, group, None, 0)
                if count < 0 or (count == 0 and ctypes.get_errno()):
                    raise ExecutionUncertain("libproc group enumeration failed")
                capacity = max(256, count + 1024)
                for _ in range(8):
                    buffer = (ctypes.c_int * (capacity // 4))()
                    ctypes.set_errno(0)
                    used = self.api.proc_listpids(2, group, buffer, ctypes.sizeof(buffer))
                    if used < 0 or used % 4:
                        raise ExecutionUncertain("Invalid libproc enumeration")
                    if used == 0 and ctypes.get_errno():
                        raise ExecutionUncertain("Invalid libproc enumeration")
                    if used < ctypes.sizeof(buffer):
                        pids.extend(pid for pid in buffer[: used // 4] if pid > 0)
                        break
                    capacity *= 2
                else:
                    raise ExecutionUncertain("Truncated libproc enumeration")
        for pid in set(pids):
            row = self.identity(pid)
            if row is not None and row["pgid"] in groups:
                rows.append(row)
        return dict(
            backend=self.backend,
            complete=True,
            groups=sorted(groups),
            members=sorted(rows, key=lambda r: r["pid"]),
        )


def write_record(path, value, *, replace=False):
    from corsi.substrate.storage._archive_storage import durable_publish, encode_json

    durable_publish(Path(path), encode_json(value), replace=replace)


@contextmanager
def admission(root):
    """Serialize launch+registration with closure; crashed launchers release flock."""
    import fcntl

    root = Path(root)
    with (root / "admission.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (root / "closed.json").exists() or (root / "stopping").exists():
            raise ExecutionUncertain("Process scope no longer accepts launches")
        yield


@asynccontextmanager
async def async_admission(root):
    import fcntl

    if root is None:
        yield
        return
    import asyncio

    root = Path(root)
    with (root / "admission.lock").open("a+b") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.01)
        if (root / "closed.json").exists() or (root / "stopping").exists():
            raise ExecutionUncertain("Process scope no longer accepts launches")
        yield


def register(root, pid, *, source):
    identity = ProcessProbe().identity(pid)
    if identity is None or identity["pgid"] != pid:
        raise ExecutionUncertain("New process scope identity unavailable")
    write_record(Path(root) / str(pid), dict(identity, source=source))
    return identity


def safe_process_identity(pid: int) -> dict | None:
    """Best-effort ProcessProbe identity snapshot for ``pid``."""
    try:
        return ProcessProbe().identity(pid)
    except ExecutionUncertain:
        return None


def _is_valid_pid(pid: object) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def format_proc_start_token(backend: str, start: str) -> str:
    """Format a backend-scoped process start identity token."""
    return f"{backend}:{start}"


def get_proc_start_token(pid: int) -> str | None:
    """Return a backend-scoped start token for a live non-zombie pid, or None."""
    if not _is_valid_pid(pid) or os.name == "nt":
        return None
    try:
        probe = ProcessProbe()
        identity = probe.identity(pid)
    except (ExecutionUncertain, OSError):
        return None
    if not isinstance(identity, dict) or identity.get("zombie"):
        return None
    start = identity.get("start")
    if not isinstance(start, str) or not start.strip():
        return None
    return format_proc_start_token(probe.backend, start)


def get_process_group_id(pid: int) -> int | None:
    """Return the process group ID for pid, or None if unavailable."""
    if not _is_valid_pid(pid) or os.name == "nt" or not hasattr(os, "getpgid"):
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def process_identity_state(pid: int, expected_token: str | None) -> str:
    """Classify pid against expected_token as 'match', 'dead', 'mismatch', or 'unknown'.

    Zombie processes and absent PIDs are treated as 'dead' so callers do not
    report an already-exited zombie as a live PID-identity mismatch.
    """
    if not _is_valid_pid(pid):
        return "dead"
    if os.name == "nt":
        return "unknown"
    try:
        probe = ProcessProbe()
        identity = probe.identity(pid)
    except (ExecutionUncertain, OSError):
        return "unknown"
    if identity is None or identity.get("zombie"):
        return "dead"
    if not isinstance(expected_token, str) or not expected_token:
        return "mismatch"
    start = identity.get("start")
    if not isinstance(start, str) or not start.strip():
        return "unknown"
    return "match" if format_proc_start_token(probe.backend, start) == expected_token else "mismatch"


def verify_process_identity(pid: int, expected_token: str) -> bool:
    """Return True only when pid is alive (non-zombie) and matches expected_token."""
    return process_identity_state(pid, expected_token) == "match"


def _should_signal_process_group(pid: int, pgid: int) -> bool:
    if not _is_valid_pid(pgid) or pgid != pid:
        return False
    if not hasattr(os, "killpg") or not hasattr(os, "getpgrp"):
        return False
    return get_process_group_id(pid) == pgid and pgid != os.getpgrp()


def signal_process_group_verified(pid: int, pgid: int, expected_token: str, sig: int) -> bool:
    """Re-verify process start identity and send sig to its group or pid."""
    if not verify_process_identity(pid, expected_token):
        return False
    try:
        if _should_signal_process_group(pid, pgid):
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


def safe_killpg(
    pid: int,
    expected_identity: dict | None,
    sig: int = signal.SIGKILL,
    *,
    reaped: bool = False,
) -> bool:
    """Send ``sig`` to process group ``pid`` without hitting a recycled PGID."""
    if reaped:
        if expected_identity is None:
            return False
        try:
            current = ProcessProbe().identity(pid)
        except ExecutionUncertain:
            return False
        if current is not None and (
            current.get("start") != expected_identity.get("start") or current.get("pgid") != pid
        ):
            return False
    elif expected_identity is not None:
        try:
            current = ProcessProbe().identity(pid)
        except ExecutionUncertain:
            current = None
        if current is not None and (
            current.get("start") != expected_identity.get("start") or current.get("pgid") != pid
        ):
            return False
    try:
        os.killpg(pid, sig)
        return True
    except OSError:
        return False


def register_outer_scope(pid: int, *, source: str) -> Path | None:
    """Register a newly spawned process group with ``CORSI_EXECUTION_SCOPES`` if active."""
    if os.name != "posix":
        return None
    outer = os.environ.get("CORSI_EXECUTION_SCOPES")
    if not outer:
        return None
    directory = Path(outer)
    identity = ProcessProbe().identity(pid)
    if identity is None:
        return None
    try:
        register(directory, pid, source=source)
    except ExecutionUncertain:
        if ProcessProbe().identity(pid) is None:
            return None
        safe_killpg(pid, identity, signal.SIGKILL)
        raise
    except BaseException:
        safe_killpg(pid, identity, signal.SIGKILL)
        raise
    return directory / str(pid)


def confirm_outer_scope_empty(
    record_path: Path | None,
    *,
    probe: ProcessProbe | None = None,
    interval_sec: float = 0.025,
) -> bool:
    """Mark an outer-scope record confirmed empty after two consecutive empty probes."""
    if record_path is None or not record_path.exists():
        return False
    try:
        row = json.loads(record_path.read_bytes())
    except (OSError, ValueError):
        return False
    pgid = row.get("pgid")
    if pgid is None:
        return False
    pid = row.get("pid")
    start = row.get("start")
    identities = {int(pid): start} if pid is not None and start else None
    if probe is None:
        try:
            probe = ProcessProbe()
        except ExecutionUncertain:
            return False

    def _is_empty() -> bool:
        try:
            observation = probe.observe({int(pgid)})
        except Exception:
            return False
        if not observation.get("complete"):
            return False
        members = observation.get("members", ())
        if identities:
            for member in members:
                if member.get("pid") in identities and member.get("start") != identities[member["pid"]]:
                    return False
        return not any(not member.get("zombie") for member in members)

    if not _is_empty():
        return False
    time.sleep(max(0.0, interval_sec))
    if not _is_empty():
        return False
    try:
        write_record(record_path, dict(row, confirmed_empty=True), replace=True)
    except OSError:
        return False
    return True


def close_admission(root, deadline):
    import fcntl

    root = Path(root)
    # Stop admitting new launchers while waiting for an accepted launch to finish.
    (root / "stopping").touch(exist_ok=True)
    with (root / "admission.lock").open("a+b") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise ExecutionUncertain("In-flight registration did not complete") from exc
                time.sleep(0.01)
        if not (root / "closed.json").exists():
            write_record(root / "closed.json", dict(state="stopping", at=time.time()))
        if any(root.glob("pending-*")):
            raise ExecutionUncertain("Interrupted in-flight registration remains unresolved")


def records(root):
    result = []
    for path in Path(root).iterdir():
        if path.name.isdigit():
            row = json.loads(path.read_bytes())
            if row.get("pid") != int(path.name) or row.get("pgid") != int(path.name) or not row.get("start"):
                raise ExecutionUncertain("Process registration identity is incomplete")
            result.append(row)
    return result


def confirm_empty(groups, *, deadline, terminate=False, reaped=True, probe=None, identities=None):
    probe = probe or ProcessProbe()
    empty = count = 0
    last = None

    def uncertain(reason):
        error = ExecutionUncertain(reason)
        error.evidence = dict(
            schema_version=1,
            confirmed=False,
            backend=probe.backend,
            scope_ids=sorted(groups),
            observations=count,
            empty_observations=empty,
            last_observation=last,
            direct_children_reaped=reaped,
            residual=[] if last is None else last.get("members", []),
            errors=[reason],
        )
        return error

    while time.monotonic() < deadline:
        try:
            last = probe.observe(groups)
        except Exception as exc:
            raise uncertain(f"Process observation failed ({type(exc).__name__})") from exc
        if not last.get("complete"):
            raise uncertain("Incomplete process observation")
        count += 1
        if identities:
            for row in last["members"]:
                if row["pid"] in identities and row["start"] != identities[row["pid"]]:
                    raise uncertain("Process group identity was reused")
        live = [r for r in last["members"] if not r["zombie"]]
        if live:
            empty = 0
            if not terminate:
                raise uncertain("Previous process range still contains live members")
            for group in groups:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Re-observe on the next pass: a concurrent exit may have
                    # removed the last signalable member. Persistent live ranges
                    # still fail at the independent cleanup deadline.
                    continue
        else:
            empty += 1
            if empty == 2 and reaped:
                return dict(
                    schema_version=1,
                    confirmed=True,
                    backend=probe.backend,
                    scope_ids=sorted(groups),
                    observations=count,
                    empty_observations=empty,
                    last_observation=last,
                    direct_children_reaped=True,
                    residual=[],
                    errors=[],
                )
        time.sleep(0.02)
    raise uncertain("Process range cleanup deadline expired")
