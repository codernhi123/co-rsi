# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hold an OS lease for a workspace for the lifetime of its Lab process."""

import atexit
import os
import threading
from pathlib import Path

_leases = {}
_guard = threading.Lock()


class WorkspaceBusy(RuntimeError):
    code = "WORKSPACE_BUSY"


def acquire(root, filename="service.lock"):
    """Reject a second process before reads can refresh shared job state."""
    root = Path(root).resolve()
    with _guard:
        key = (root, filename)
        if key in _leases:
            return
        directory = root / "local_runs/.rsi_lab"
        directory.mkdir(parents=True, exist_ok=True)
        stream = (directory / filename).open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if stream.seek(0, 2) == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            stream.close()
            raise WorkspaceBusy("该工作区已由另一个 Lab 服务使用，请先停止原服务。") from error
        _leases[key] = stream


def release_all():
    """Release ownership after the service has stopped accepting requests."""
    with _guard:
        for stream in _leases.values():
            stream.close()
        _leases.clear()


atexit.register(release_all)
