# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone Linux supervisor sent to the verifier over the existing SSH channel."""

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def process(path):
    text = (path / "stat").read_text()
    fields = text.rpartition(")")[2].split()
    return int(fields[1]), fields[19], fields[0]


def processes():
    rows = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            rows[int(path.name)] = process(path)
        except (FileNotFoundError, ProcessLookupError):
            pass
    return rows


def descendants(rows, parent):
    owned = {parent}
    while True:
        children = {pid for pid, (ppid, _, _) in rows.items() if ppid in owned}
        if children <= owned:
            return owned - {parent}
        owned |= children


def supervise(request):
    # Subreaping preserves ownership even when the grader daemonizes or setsid().
    # Refuse to start a job when that proof cannot be established.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("Remote child subreaper could not be installed")
    cancelled = False

    def cancel(signum, frame):
        nonlocal cancelled
        cancelled = True

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, cancel)
    child = subprocess.Popen(["/bin/bash", "-lc", request["script"]], start_new_session=True)
    deadline = time.monotonic() + request["timeout"]
    while child.poll() is None and not cancelled and time.monotonic() < deadline:
        time.sleep(0.05)
    timed_out = child.poll() is None and not cancelled
    code = child.poll()
    cleanup_end = time.monotonic() + request["cleanup_timeout"]
    started = time.monotonic()
    remaining = {}
    empty_checks = 0
    while time.monotonic() < cleanup_end:
        child.poll()  # Reap the direct child through Popen, retaining its exit code.
        rows = processes()
        owned = descendants(rows, os.getpid())
        remaining = {pid: rows[pid] for pid in owned if rows[pid][2] != "Z"}
        for pid in owned:
            if pid == child.pid:
                continue
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, ProcessLookupError):
                pass
        if not remaining:
            empty_checks += 1
            if empty_checks >= 2:
                break
        else:
            empty_checks = 0
        sig = (
            signal.SIGTERM if time.monotonic() - started < min(0.5, request["cleanup_timeout"] / 3) else signal.SIGKILL
        )
        # Stop the root first; rescan adopted descendants on every pass. A PID is
        # signalled only while its start time still matches this owned snapshot.
        for pid in sorted(remaining, key=lambda pid: pid != child.pid):
            try:
                current = process(Path("/proc") / str(pid))
                prev_entry = remaining.get(pid)
                if prev_entry is None or current[1] != prev_entry[1]:
                    continue
                os.kill(pid, sig)
            except (ProcessLookupError, FileNotFoundError):
                pass
        time.sleep(0.05)
    # Reap descendants killed near the deadline before emitting the receipt.
    child.poll()
    rows = processes()
    for pid in descendants(rows, os.getpid()):
        if pid != child.pid:
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, ProcessLookupError):
                pass
    rows = processes()
    remaining = [pid for pid in descendants(rows, os.getpid()) if rows[pid][2] != "Z"]
    result = dict(
        protocol_version=1,
        nonce=request["nonce"],
        subreaper=True,
        cleanup_confirmed=not remaining,
        remaining_pids=remaining,
        timed_out=timed_out,
        cancelled=cancelled,
        code=code if code is not None else (124 if timed_out else 130),
    )
    receipt = Path(request["receipt"])
    temporary = receipt.with_suffix(".tmp")
    temporary.write_text(json.dumps(result))
    temporary.replace(receipt)
    return result


def _main():
    result = supervise(json.loads(sys.argv[1]))
    return result["code"] if result["cleanup_confirmed"] else 125


if __name__ == "__main__":
    sys.exit(_main())
